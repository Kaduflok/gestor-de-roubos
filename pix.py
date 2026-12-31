"""Lê o Pix copia e cola (BR Code) e diz para quem o dinheiro vai."""
import re

INICIO = re.compile(r"000201")


def crc16(texto: str) -> str:
    crc = 0xFFFF
    for b in texto.encode("utf-8"):
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1) & 0xFFFF
    return f"{crc:04X}"


def _campos(s: str) -> dict[str, str]:
    saida, i = {}, 0
    while i < len(s):
        if not (s[i:i + 4].isdigit() and s[i:i + 4].isascii()) or len(s[i:i + 4]) < 4:
            raise ValueError("BR Code malformado")
        tam = int(s[i + 2:i + 4])
        valor = s[i + 4:i + 4 + tam]
        if len(valor) != tam:
            raise ValueError("BR Code cortado")
        saida[s[i:i + 2]] = valor
        i += 4 + tam
    return saida


def _fim(s: str) -> int | None:
    """Percorre os campos até o CRC (63), que é sempre o último."""
    i = 0
    while i + 4 <= len(s) and s[i:i + 4].isdigit():
        tam = int(s[i + 2:i + 4])
        if s[i:i + 2] == "63":
            return i + 8 if tam == 4 and i + 8 <= len(s) else None
        i += 4 + tam
    return None


def extrair(texto: str) -> list[dict]:
    """Devolve cada Pix válido (CRC conferido) encontrado no texto."""
    achados = []
    for m in INICIO.finditer(texto or ""):
        resto = texto[m.start():]
        fim = _fim(resto)
        if not fim:
            continue
        codigo = resto[:fim]
        if crc16(codigo[:-4]) != codigo[-4:].upper():
            continue
        try:
            c = _campos(codigo)
            conta = next((_campos(c[k]) for k in map(str, range(26, 52))
                          if "br.gov.bcb.pix" in c.get(k, "").lower()), None)
            extra = _campos(c["62"]) if "62" in c else {}
        except ValueError:
            continue
        if not conta:
            continue
        url = conta.get("25", "")
        chave = conta.get("01", "")
        txid = extra.get("05", "")
        achados.append({
            "codigo": codigo,
            # Pix dinâmico muda a URL a cada cobrança; o que se repete é o servidor.
            "destino": "servidor " + url.split("/")[0].lower() if url else "chave " + chave,
            "nome": c.get("59", "").strip(),
            "valor": c.get("54", ""),
            "txid": "" if set(txid) <= {"*"} else txid,
        })
    return achados
