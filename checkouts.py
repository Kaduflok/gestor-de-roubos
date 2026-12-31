"""Abre cada checkout da Stripe que o bot mandou e anota se ele já foi concluído. Só olha a página: não clica nem preenche.

A Stripe mostra o mesmo texto para "pago" e para "prazo vencido". O que separa os dois é a hora: o link vale 24 horas,
então um link fechado antes disso foi concluído. Depois das 24 horas não dá mais para saber."""
import html
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import threading
import time

from banco import Banco

LINK = re.compile(r"https://checkout\.stripe\.com/[\w./%#?=&+*~\-]*?(cs_(?:live|test)_\w+)[\w./%#?=&+*~\-]*")
PRAZO = int(23.5 * 3600)        # meia hora de folga antes das 24 horas
CONFERIR_COM = [600, 3600, 3 * 3600, 8 * 3600, 22 * 3600]  # idades do link em que ele é aberto
ULTIMA = CONFERIR_COM[-1]
INTERVALO, DESCANSO, LIMITE = 20, 1800, 45
VALOR = re.compile(r"(?:R\$|US\$|\$|€|£)\s?\d[\d.,]*\d")


def navegador() -> str | None:
    """O Edge vem com o Windows; o Chrome serve no lugar dele."""
    for base in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        for resto in (r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"):
            p = pathlib.Path(os.environ.get(base) or "C:/nada") / resto
            if p.exists():
                return str(p)
    return None


def interpretar(pagina: str) -> tuple[str, str]:
    """'fechado', 'aberto' ou 'outro', e o valor que a página mostra."""
    t = re.sub(r"<(script|style|template|noscript)\b.*?</\1>", "", pagina, flags=re.S)
    t = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", t)).split())
    if "all done here" in t:
        return "fechado", ""
    valor = VALOR.search(t)
    return ("aberto", valor.group(0)) if valor and "Powered by Stripe" in t else ("outro", "")


def abrir(url: str) -> str:
    """Abre a página no navegador do Windows, sem janela e sem guardar nada de um cliente para o outro."""
    prog = navegador()
    if not prog:
        raise FileNotFoundError("navegador")
    pasta = pathlib.Path(tempfile.gettempdir()) / f"gestor_checkout_{os.getpid()}"
    shutil.rmtree(pasta, ignore_errors=True)
    pasta.mkdir(exist_ok=True)
    saida = pasta / "pagina.txt"
    try:
        with open(saida, "wb") as f:
            p = subprocess.Popen(
                [prog, "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions", "--mute-audio",
                 "--lang=en-US", f"--user-data-dir={pasta / 'perfil'}", "--virtual-time-budget=8000", "--dump-dom", url],
                stdout=f, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        fim = time.time() + LIMITE
        try:
            while p.poll() is None and time.time() < fim and b"</html>" not in saida.read_bytes()[-300:]:
                time.sleep(0.3)
        finally:
            if p.poll() is None:  # às vezes ele termina a página e não fecha sozinho
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return saida.read_text("utf-8", "replace")
    finally:
        shutil.rmtree(pasta, ignore_errors=True)


def anotar_novos(b: Banco) -> dict:
    """Registra os checkouts das mensagens do bot. Devolve o endereço de cada um."""
    urls, linhas = {}, {}
    for m in b.q("SELECT id, user_id, ts, texto, links FROM mensagens WHERE do_bot=1"
                 " AND (links LIKE '%checkout.stripe.com/%' OR texto LIKE '%checkout.stripe.com/%') ORDER BY ts DESC"):
        for achado in LINK.finditer(f"{m['links']} {m['texto']}"):
            urls[achado.group(1)] = achado.group(0)
            linhas[achado.group(1)] = (achado.group(1), m["user_id"], m["id"], m["ts"])  # fica o envio mais antigo
    ja = {r["id"]: r["ts"] for r in b.q("SELECT id, ts FROM checkouts")}
    novas = [l for l in linhas.values() if l[3] < ja.get(l[0], float("inf"))]
    if novas:
        with b.c:
            b.c.executemany("INSERT INTO checkouts(id,user_id,msg_id,ts) VALUES(?,?,?,?)"
                            " ON CONFLICT(id) DO UPDATE SET msg_id=excluded.msg_id, ts=excluded.ts", novas)
    return urls


def na_vez(c, agora: int) -> bool:
    idade = agora - c["ts"]
    if c["fechado"] or idade >= PRAZO or agora - (c["tentou"] or 0) < 600:
        return False
    visto = (c["aberto"] or c["ts"]) - c["ts"]
    return any(visto < marca <= idade for marca in CONFERIR_COM)


def situacao(c, agora: int) -> str:
    if c["fechado"]:
        return "pago" if c["fechado"] - c["ts"] < PRAZO else "sem_saber"
    if agora - c["ts"] < PRAZO:
        return "aberto" if c["aberto"] else "na_fila"
    return "nao_pago" if c["aberto"] and c["aberto"] - c["ts"] >= ULTIMA else "sem_saber"


def por_cliente(b: Banco) -> dict:
    agora, saida = int(time.time()), {}
    for c in b.q("SELECT * FROM checkouts ORDER BY ts"):
        saida.setdefault(c["user_id"], []).append(
            {"situacao": situacao(c, agora), "ts": c["ts"], "visto": c["fechado"] or c["aberto"], "valor": c["valor"] or ""})
    return saida


class Verificador:
    abrir = staticmethod(abrir)  # trocado nos testes

    def __init__(self, caminho_db: str):
        self.db, self.erro, self.falhas, self.linha = caminho_db, "", 0, None
        self.acordar = threading.Event()

    def iniciar(self):
        if self.linha is None:
            self.linha = threading.Thread(target=self._vigiar, daemon=True)
            self.linha.start()

    def ligar(self, sim: bool):
        b = Banco(self.db)
        try:
            b.set_meta("checkouts_pausados", not sim)
        finally:
            b.c.close()
        self.erro, self.falhas = "", 0
        self.acordar.set()

    def _vigiar(self):
        while True:
            try:
                fez = self.um()
            except Exception as e:
                fez, self.erro = False, ("Não achei o Edge nem o Chrome neste computador." if isinstance(e, FileNotFoundError)
                                         else "Não consegui abrir os checkouts agora. Tento de novo em alguns minutos.")
            self.acordar.wait(1 if fez else DESCANSO if self.falhas >= 3 else INTERVALO)
            self.acordar.clear()

    def um(self) -> bool:
        """Confere um checkout, começando pelo que vence primeiro. Devolve se havia algum."""
        b = Banco(self.db)
        try:
            if b.meta("checkouts_pausados"):
                return False
            urls, agora = anotar_novos(b), int(time.time())
            fila = [c for c in b.q("SELECT * FROM checkouts WHERE ts>? ORDER BY ts", agora - PRAZO)
                    if c["id"] in urls and na_vez(c, agora)]
            if not fila:
                return False
            c = fila[0]
            b.x("UPDATE checkouts SET tentou=? WHERE id=?", agora, c["id"])
            estado, valor = interpretar(self.abrir(urls[c["id"]]))
            agora = int(time.time())
            if estado == "outro":
                self.falhas += 1
                if self.falhas >= 3:
                    self.erro = "A Stripe não mostrou os últimos checkouts. Tento de novo em meia hora."
                return self.falhas < 3
            self.erro, self.falhas = "", 0
            if estado == "fechado":
                b.x("UPDATE checkouts SET fechado=? WHERE id=?", agora, c["id"])
            else:
                b.x("UPDATE checkouts SET aberto=?, valor=? WHERE id=?", agora, valor, c["id"])
            return True
        finally:
            b.c.close()

    def estado(self, b: Banco) -> dict:
        agora = int(time.time())
        cs = b.q("SELECT * FROM checkouts")
        n = {}
        for c in cs:
            s = situacao(c, agora)
            n[s] = n.get(s, 0) + 1
        return {"pausado": bool(b.meta("checkouts_pausados")), "erro": self.erro, "total": len(cs), "n": n,
                "fila": sum(na_vez(c, agora) for c in cs)}
