"""Publicador agendado de Reels de teste.

Le a aba de videos de uma planilha Google e publica como Reel de teste pela API
do Instagram os videos com Acao = "OK PUBLICAR!" cujo horario em "Publicar em"
ja chegou. Manda a Meta o link direto do video numa pasta do Google Drive (a
pasta precisa estar como "qualquer pessoa com o link"). O resultado vai para
colunas proprias do robo (IG Media ID, IG Postado em, IG Link, IG Erro).

Variaveis: IG_USER_ID, IG_TOKEN, GOOGLE_SA_JSON, SHEET_ID, DRIVE_FOLDER_ID,
           GRAPH_VERSION (opcional), VIDEOS_ABA (opcional), FUSO (opcional)

Comandos:
    python autopost.py status   -> confere conta, cota, planilha e pasta
    python autopost.py postar   -> publica os videos aprovados cujo horario chegou
"""

import json
import os
import re
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

GRAPH = "https://graph.facebook.com"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
DRIVE = "https://www.googleapis.com/drive/v3/files"

VIDEOS_ABA = os.environ.get("VIDEOS_ABA", "Vídeos gerados")
APROVADO = "OK PUBLICAR!"
ATRASO_MAX_H = 24  # agendado ha mais tempo que isso nao publica sozinho
FUSO = ZoneInfo(os.environ.get("FUSO", "America/Sao_Paulo"))
MAX_POR_RODADA = 2

COL_ID, COL_ACAO, COL_QUANDO, COL_LEGENDA = "ID", "Ação", "Publicar em", "Legenda"
COL_MEDIA, COL_POSTADO, COL_LINK, COL_ERRO = "IG Media ID", "IG Postado em", "IG Link", "IG Erro"
COL_HIST = "IG Anteriores"
COLUNAS_ROBO = [COL_MEDIA, COL_POSTADO, COL_LINK, COL_ERRO, COL_HIST]


# ------------------------------------------------------------------ config

def env(nome, obrigatoria=True):
    v = os.environ.get(nome, "").strip()
    if obrigatoria and not v:
        sair(f"Falta a variavel/segredo {nome}.")
    return v


def sair(msg):
    print(f"ERRO: {msg}")
    sys.exit(1)


class Cfg:
    def __init__(self):
        self.ig_user = env("IG_USER_ID")
        self.ig_token = env("IG_TOKEN")
        self.sheet = env("SHEET_ID")
        self.pasta = env("DRIVE_FOLDER_ID")
        self.versao = env("GRAPH_VERSION", False) or "v26.0"
        try:
            info = json.loads(env("GOOGLE_SA_JSON"))
        except json.JSONDecodeError:
            sair("GOOGLE_SA_JSON nao e um JSON valido (cole o arquivo inteiro).")
        cred = service_account.Credentials.from_service_account_info(info, scopes=[
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive.readonly",
        ])
        self.google = AuthorizedSession(cred)


# ------------------------------------------------------------------ Instagram

class ErroAPI(Exception):
    pass


def _msg_erro(r):
    try:
        e = r.json().get("error", r.json())
        msg = e.get("error_user_msg") or e.get("message") or r.text[:300]
        cod = e.get("code")
        return f"HTTP {r.status_code} - {msg}" + (f" (code {cod})" if cod else "")
    except Exception:
        return f"HTTP {r.status_code} - {r.text[:300]}"


def ig(cfg, metodo, caminho, **params):
    params["access_token"] = cfg.ig_token
    url = f"{GRAPH}/{cfg.versao}/{caminho}"
    for tentativa in range(3):
        try:
            if metodo == "GET":
                r = requests.get(url, params=params, timeout=60)
            else:
                r = requests.post(url, data=params, timeout=60)
        except requests.RequestException as e:
            if tentativa == 2:
                raise ErroAPI(f"Sem conexao com a Meta: {e}")
            time.sleep(5)
            continue
        if r.status_code >= 500 and tentativa < 2:
            time.sleep(5)
            continue
        if not r.ok:
            raise ErroAPI(_msg_erro(r))
        return r.json()


def reel_no_ar(cfg, media_id):
    """True se o reel ainda existe para a API; False se foi arquivado ou apagado
    (a API responde 'nao existe', code 100 / subcode 33)."""
    r = requests.get(f"{GRAPH}/{cfg.versao}/{media_id}",
                     params={"fields": "id", "access_token": cfg.ig_token}, timeout=60)
    if r.ok:
        return True
    try:
        e = r.json().get("error", {})
    except Exception:
        e = {}
    if e.get("code") == 100 and e.get("error_subcode") == 33:
        return False
    raise ErroAPI("Nao consegui conferir o reel anterior: " + _msg_erro(r))


def ig_post_json(cfg, caminho, corpo):
    r = requests.post(f"{GRAPH}/{cfg.versao}/{caminho}",
                      json=dict(corpo, access_token=cfg.ig_token), timeout=120)
    if not r.ok:
        raise ErroAPI(_msg_erro(r))
    return r.json()


def link_direto(file_id):
    return ("https://drive.usercontent.google.com/download?id="
            f"{file_id}&export=download&confirm=t")


def publicar_reel_teste(cfg, file_id, legenda, estrategia):
    # Reel de teste so funciona com video_url (no envio resumable a Meta
    # ignora o trial_params e publica um reel normal).
    cid = ig_post_json(cfg, f"{cfg.ig_user}/media", {
        "media_type": "REELS",
        "video_url": link_direto(file_id),
        "caption": legenda,
        "trial_params": {"graduation_strategy": estrategia},
    })["id"]
    print(f"  container {cid}; a Meta esta baixando o video")
    print("  processando", end="", flush=True)
    inicio = time.time()
    while True:
        st = ig(cfg, "GET", cid, fields="status_code,status")
        if st.get("status_code") == "FINISHED":
            print(" ok")
            break
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            print()
            raise ErroAPI(f"Processamento falhou: {st.get('status_code')} {st.get('status', '')}"
                          " (a pasta do Drive esta como 'qualquer pessoa com o link'?)")
        if time.time() - inicio > 900:
            print()
            raise ErroAPI("Processamento passou de 15 min.")
        print(".", end="", flush=True)
        time.sleep(15)
    media_id = ig(cfg, "POST", f"{cfg.ig_user}/media_publish", creation_id=cid)["id"]
    try:
        link = ig(cfg, "GET", media_id, fields="permalink").get("permalink", "")
    except ErroAPI:
        link = ""
    return media_id, link


# ------------------------------------------------------------------ Google

def g(cfg, metodo, url, **kw):
    r = cfg.google.request(metodo, url, timeout=120, **kw)
    if not r.ok:
        raise ErroAPI(f"Google {r.status_code}: {r.text[:300]}")
    return r


def aba_q(nome):
    return "'" + nome.replace("'", "''") + "'"


def ler_videos(cfg):
    """Le a aba de videos; garante as colunas do robo no fim do cabecalho."""
    r = g(cfg, "GET", f"{SHEETS}/{cfg.sheet}/values/{aba_q(VIDEOS_ABA)}!A1:BZ")
    linhas = r.json().get("values", [])
    if not linhas:
        raise ErroAPI(f"A aba '{VIDEOS_ABA}' esta vazia ou nao existe.")
    cab = {n.strip(): i for i, n in enumerate(linhas[0]) if n.strip()}
    for c in (COL_ID, COL_ACAO, COL_QUANDO):
        if c not in cab:
            raise ErroAPI(f"A aba '{VIDEOS_ABA}' precisa da coluna '{c}'.")
    faltando = [c for c in COLUNAS_ROBO if c not in cab]
    if faltando:
        inicio = len(linhas[0])
        meta = g(cfg, "GET", f"{SHEETS}/{cfg.sheet}",
                 params={"fields": "sheets.properties"}).json()
        props = next(s["properties"] for s in meta["sheets"]
                     if s["properties"]["title"] == VIDEOS_ABA)
        precisa = inicio + len(faltando) - props["gridProperties"]["columnCount"]
        if precisa > 0:
            g(cfg, "POST", f"{SHEETS}/{cfg.sheet}:batchUpdate", json={"requests": [
                {"appendDimension": {"sheetId": props["sheetId"], "dimension": "COLUMNS",
                                     "length": precisa}}]})
        g(cfg, "PUT", f"{SHEETS}/{cfg.sheet}/values/{aba_q(VIDEOS_ABA)}!{col_letra(inicio)}1",
          params={"valueInputOption": "RAW"}, json={"values": [faltando]})
        for j, c in enumerate(faltando):
            cab[c] = inicio + j
    return cab, linhas[1:]


def col_letra(i):
    s = ""
    i += 1
    while i:
        i, resto = divmod(i - 1, 26)
        s = chr(65 + resto) + s
    return s


def escrever(cfg, cab, linha_num, valores):
    """Grava so as colunas do robo pedidas, na linha da planilha (1-based)."""
    dados = []
    for nome, valor in valores.items():
        if nome not in cab or nome not in COLUNAS_ROBO:
            continue
        dados.append({"range": f"{aba_q(VIDEOS_ABA)}!{col_letra(cab[nome])}{linha_num}",
                      "values": [[valor]]})
    if dados:
        g(cfg, "POST", f"{SHEETS}/{cfg.sheet}/values:batchUpdate",
          json={"valueInputOption": "USER_ENTERED", "data": dados})


def achar_video(cfg, codigo):
    codigo = codigo.strip()
    q = (f"'{cfg.pasta}' in parents and trashed = false and "
         f"name contains '{codigo.replace(chr(39), '')}'")
    r = g(cfg, "GET", DRIVE, params={"q": q, "fields": "files(id,name,size)",
                                     "pageSize": 20})
    arquivos = [a for a in r.json().get("files", [])
                if a["name"].lower().endswith((".mp4", ".mov"))
                and (a["name"] == codigo or a["name"].startswith(codigo + " ")
                     or a["name"].startswith(codigo + "."))]
    if not arquivos:
        raise ErroAPI(f"Video '{codigo}' nao encontrado na pasta do Drive.")
    if len(arquivos) > 1:
        raise ErroAPI(f"Mais de um video para '{codigo}': "
                      + ", ".join(a["name"] for a in arquivos))
    return arquivos[0]


# ------------------------------------------------------------------ util

FORMATOS = ["%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
            "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"]


def ler_data(txt):
    txt = re.sub(r"\s+", " ", (txt or "").strip())
    for fmt in FORMATOS:
        try:
            return datetime.strptime(txt, fmt).replace(tzinfo=FUSO)
        except ValueError:
            pass
    return None


def agora():
    return datetime.now(FUSO)


def celula(linha, cab, nome):
    i = cab.get(nome)
    return linha[i].strip() if i is not None and i < len(linha) else ""


# ------------------------------------------------------------------ comandos

def cmd_status(cfg):
    perfil = ig(cfg, "GET", cfg.ig_user, fields="username,followers_count,media_count")
    lim = ig(cfg, "GET", f"{cfg.ig_user}/content_publishing_limit",
             fields="config,quota_usage")
    d = (lim.get("data") or [{}])[0]
    print(f"Instagram: ok ({perfil.get('followers_count')} seguidores, "
          f"{perfil.get('media_count')} publicacoes)")
    print(f"Cota API:  {d.get('quota_usage')} de {d.get('config', {}).get('quota_total')} em 24 h")
    cab, linhas = ler_videos(cfg)
    aprovados = [l for l in linhas if celula(l, cab, COL_ACAO).upper() == APROVADO]
    pendentes = [l for l in aprovados if not celula(l, cab, COL_MEDIA)]
    print(f"Planilha:  ok; {len(linhas)} linha(s) em '{VIDEOS_ABA}', {len(aprovados)} com "
          f"'{APROVADO}', {len(pendentes)} ainda nao publicada(s) no Instagram")
    for l in pendentes[:10]:
        print(f"           - {celula(l, cab, COL_ID)}  Publicar em: "
              f"{celula(l, cab, COL_QUANDO) or '(vazio)'}")
    r = g(cfg, "GET", DRIVE, params={
        "q": f"'{cfg.pasta}' in parents and trashed = false",
        "fields": "files(name)", "pageSize": 1000})
    n = sum(1 for a in r.json().get("files", []) if a["name"].lower().endswith((".mp4", ".mov")))
    print(f"Drive:     ok; {n} video(s) na pasta")
    print(f"Agora:     {agora():%d/%m/%Y %H:%M} ({FUSO.key})")


def cmd_postar(cfg):
    cab, linhas = ler_videos(cfg)
    agora_ = agora()
    pendentes = []
    for i, linha in enumerate(linhas, start=2):
        codigo = celula(linha, cab, COL_ID)
        if not codigo or celula(linha, cab, COL_ACAO).upper() != APROVADO:
            continue
        if celula(linha, cab, COL_ERRO):
            continue
        quando_txt = celula(linha, cab, COL_QUANDO)
        if not quando_txt:
            continue
        quando = ler_data(quando_txt)
        if quando is None:
            escrever(cfg, cab, i, {COL_ERRO: f"Data invalida em '{COL_QUANDO}': {quando_txt}"})
            continue
        if quando > agora_:
            continue
        anterior = celula(linha, cab, COL_MEDIA)
        if anterior:
            # Ja publicado: so reposta se 'Publicar em' for mais novo que a
            # ultima publicacao E o reel anterior tiver sido arquivado/apagado.
            postado = ler_data(celula(linha, cab, COL_POSTADO))
            if postado is None or quando <= postado:
                continue
        atraso_h = (agora_ - quando).total_seconds() / 3600
        if atraso_h > ATRASO_MAX_H:
            escrever(cfg, cab, i, {COL_ERRO: f"Horario passou ha {atraso_h:.0f} h sem publicar; "
                                             f"ajuste '{COL_QUANDO}' e apague este erro"})
            continue
        if anterior:
            try:
                no_ar = reel_no_ar(cfg, anterior)
            except ErroAPI as e:
                print(f"Linha {i}: {codigo}: {e}")
                continue
            if no_ar:
                escrever(cfg, cab, i, {COL_ERRO: "Repostagem pedida, mas o reel anterior ainda "
                                                 "esta no ar: arquive-o e apague este erro"})
                continue
        pendentes.append((quando, i, linha))
    pendentes.sort(key=lambda x: (x[0], x[1]))
    print(f"{agora_:%d/%m/%Y %H:%M}: {len(pendentes)} publicacao(oes) no horario")
    if not pendentes:
        return

    lim = ig(cfg, "GET", f"{cfg.ig_user}/content_publishing_limit", fields="config,quota_usage")
    d = (lim.get("data") or [{}])[0]
    livre = int(d.get("config", {}).get("quota_total", 0)) - int(d.get("quota_usage", 0))
    if livre <= 0:
        print("Cota da API esgotada; tenta na proxima rodada.")
        return

    for quando, num, linha in pendentes[:min(MAX_POR_RODADA, livre)]:
        codigo = celula(linha, cab, COL_ID)
        legenda = celula(linha, cab, COL_LEGENDA)
        print(f"Linha {num}: {codigo} (Publicar em {quando:%d/%m %H:%M})")
        try:
            arq = achar_video(cfg, codigo)
            media_id, link = publicar_reel_teste(cfg, arq["id"], legenda, "MANUAL")
        except ErroAPI as e:
            print(f"  ERRO: {e}")
            escrever(cfg, cab, num, {COL_ERRO: f"{agora():%d/%m/%Y %H:%M} {e}"[:500]})
            continue
        valores = {COL_MEDIA: media_id, COL_LINK: link,
                   COL_POSTADO: f"{agora():%d/%m/%Y %H:%M}"}
        anterior = celula(linha, cab, COL_MEDIA)
        if anterior:
            hist = celula(linha, cab, COL_HIST)
            reg = f"{anterior} ({celula(linha, cab, COL_POSTADO)})"
            valores[COL_HIST] = f"{hist}; {reg}" if hist else reg
        escrever(cfg, cab, num, valores)
        print("  publicado (Media ID e link gravados na planilha)")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("status", "postar"):
        sair("uso: python autopost.py status|postar")
    cfg = Cfg()
    try:
        {"status": cmd_status, "postar": cmd_postar}[sys.argv[1]](cfg)
    except ErroAPI as e:
        sair(str(e))


if __name__ == "__main__":
    main()
