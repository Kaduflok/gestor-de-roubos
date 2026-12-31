"""Banco local (SQLite). Fica só no computador de quem roda o monitor."""
import contextlib
import hashlib
import json
import sqlite3
import time

ESQUEMA = """
CREATE TABLE IF NOT EXISTS mensagens(
  id INTEGER, versao TEXT, user_id INTEGER, do_bot INTEGER, ts INTEGER, texto TEXT,
  links TEXT, midia INTEGER, ia INTEGER DEFAULT 0, PRIMARY KEY(id, versao));
CREATE INDEX IF NOT EXISTS i_msg ON mensagens(user_id, id);
CREATE TABLE IF NOT EXISTS usuarios(id INTEGER PRIMARY KEY, username TEXT);
CREATE TABLE IF NOT EXISTS pix(
  msg_id INTEGER, user_id INTEGER, ts INTEGER, destino TEXT, nome TEXT, valor TEXT, txid TEXT,
  codigo TEXT, UNIQUE(msg_id, codigo));
CREATE INDEX IF NOT EXISTS i_pix ON pix(user_id);
CREATE TABLE IF NOT EXISTS sinais(
  user_id INTEGER, tipo TEXT, msg_id INTEGER, ts INTEGER, UNIQUE(msg_id, tipo));
CREATE TABLE IF NOT EXISTS links(
  link TEXT, msg_id INTEGER, user_id INTEGER, ts INTEGER, UNIQUE(link, msg_id));
CREATE TABLE IF NOT EXISTS titulos(link TEXT PRIMARY KEY, titulo TEXT, visto INTEGER);
CREATE TABLE IF NOT EXISTS entradas(
  user_id INTEGER, chat_id INTEGER, titulo TEXT, ts INTEGER, link TEXT,
  UNIQUE(user_id, chat_id, ts));
CREATE TABLE IF NOT EXISTS presenca(user_id INTEGER PRIMARY KEY, situacao TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS leituras_ia(
  msg_id INTEGER, user_id INTEGER, ts INTEGER, categoria TEXT, trecho TEXT, motivo TEXT,
  UNIQUE(msg_id, categoria));
CREATE TABLE IF NOT EXISTS textos_bot(codigo TEXT PRIMARY KEY, msg_id INTEGER, ts INTEGER, sem_leitura INTEGER);
CREATE TABLE IF NOT EXISTS vendas(
  telegram_id TEXT, username TEXT, txid TEXT, valor TEXT, ts INTEGER, arquivo TEXT);
CREATE TABLE IF NOT EXISTS plataforma(
  chave TEXT PRIMARY KEY, ts INTEGER, comprador TEXT, username TEXT, bot TEXT, plano TEXT,
  valor REAL, moeda TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS checkouts(
  id TEXT PRIMARY KEY, user_id INTEGER, msg_id INTEGER, ts INTEGER, aberto INTEGER, fechado INTEGER,
  valor TEXT, tentou INTEGER);
CREATE TABLE IF NOT EXISTS vistas(id INTEGER PRIMARY KEY, visto INTEGER, suspeita INTEGER, sumiu INTEGER);
CREATE TABLE IF NOT EXISTS provas(user_id INTEGER PRIMARY KEY, codigo TEXT, ts INTEGER, arquivo TEXT);
CREATE TABLE IF NOT EXISTS conferidos(chave TEXT PRIMARY KEY, ts INTEGER);
CREATE TABLE IF NOT EXISTS meta(chave TEXT PRIMARY KEY, valor TEXT);
"""


class Banco:
    def __init__(self, caminho="monitor.db"):
        self.c = sqlite3.connect(caminho)
        self.c.row_factory = sqlite3.Row
        # WAL: a tela lê sem esperar o monitor terminar de gravar. O modo fica guardado no próprio arquivo.
        if self.c.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            with contextlib.suppress(sqlite3.OperationalError):  # em uso por outra janela: fica para a próxima abertura
                self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA synchronous=NORMAL")
        self.c.executescript(ESQUEMA)
        self.juntando = False

    @contextlib.contextmanager
    def junto(self):
        """Grava tudo de uma vez: em disco lento, cada gravação separada custa quase meio segundo.
        Não use await aqui dentro. Se algo falha, nada do bloco fica gravado."""
        self.juntando = True
        try:
            with self.c:
                yield
        finally:
            self.juntando = False

    def q(self, sql, *args):
        return self.c.execute(sql, args).fetchall()

    def x(self, sql, *args):
        if self.juntando:
            return self.c.execute(sql, args).rowcount
        with self.c:
            return self.c.execute(sql, args).rowcount

    def meta(self, chave, padrao=None):
        r = self.q("SELECT valor FROM meta WHERE chave=?", chave)
        return json.loads(r[0][0]) if r else padrao

    def set_meta(self, chave, valor):
        self.x("INSERT OR REPLACE INTO meta VALUES(?,?)", chave, json.dumps(valor))

    def salvar_mensagem(self, m: dict) -> bool:
        """Guarda cada versão da mensagem: se o bot editar um Pix, as duas ficam."""
        base = json.dumps([m["texto"], sorted(m["links"])], ensure_ascii=False)
        versao = hashlib.sha256(base.encode()).hexdigest()
        return bool(self.x(
            "INSERT OR IGNORE INTO mensagens(id,versao,user_id,do_bot,ts,texto,links,midia)"
            " VALUES(?,?,?,?,?,?,?,?)", m["id"], versao, m["user_id"], int(m["do_bot"]),
            m["ts"], m["texto"], json.dumps(m["links"]), int(m["midia"])))

    LIMPAVEIS = ("FROM mensagens WHERE ts<? AND user_id NOT IN (SELECT user_id FROM sinais)"
                 " AND user_id NOT IN (SELECT user_id FROM leituras_ia)"
                 " AND user_id NOT IN (SELECT user_id FROM pix)"
                 " AND user_id NOT IN (SELECT user_id FROM checkouts)"
                 " AND links NOT LIKE '%stripe.com/%' AND texto NOT LIKE '%stripe.com/%'"
                 " AND id NOT IN (SELECT id FROM vistas WHERE sumiu IS NOT NULL)")

    def limpar(self, dias: int) -> int:
        """Apaga conversas antigas de quem não tem nenhum sinal de pagamento nem relato."""
        return self.x("DELETE " + self.LIMPAVEIS, int(time.time()) - dias * 86400)

    def contar_limpaveis(self, dias: int) -> int:
        return self.q("SELECT COUNT(*) " + self.LIMPAVEIS, int(time.time()) - dias * 86400)[0][0]
