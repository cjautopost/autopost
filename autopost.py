"""Publicador agendado de Reels de teste.

Le uma fila numa planilha Google e publica como Reel de teste pela API do
Instagram, mandando a Meta o link direto do video numa pasta do Google Drive
(a pasta precisa estar como "qualquer pessoa com o link"). So publica videos
aprovados (coluna Acao = "OK PUBLICAR!" na aba de videos). Pensado para rodar no
GitHub Actions; todos os IDs e chaves vem de variaveis de ambiente (segredos).

Variaveis: IG_USER_ID, IG_TOKEN, GOOGLE_SA_JSON, SHEET_ID, DRIVE_FOLDER_ID,
           GRAPH_VERSION (opcional), FILA_ABA (opcional), FUSO (opcional)

Comandos:
    python autopost.py status   -> confere conta, cota, planilha e pasta
    python autopost.py postar   -> publica as linhas da fila cujo horario chegou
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

FILA_ABA = os.environ.get("FILA_ABA", "Testes Instagram")
VIDEOS_ABA = os.environ.get("VIDEOS_ABA", "Vídeos gerados")
APROVADO = "OK PUBLICAR!"
ATRASO_MAX_H = 24  # agendado ha mais tempo que isso nao publica sozinho
FUSO = ZoneInfo(os.environ.get("FUSO", "America/Sao_Paulo"))
MAX_POR_RODADA = 2

COLUNAS = [
    "Vídeo gerado", "Agendar para", "Legenda", "Estratégia",
    "Media ID", "Postado em", "Link",
    "Views", "Alcance", "Compart.", "Salvam.", "Tempo médio (s)", "Seguidores",
    "Tx compart.", "Tx salvam.", "Retenção", "Nota", "Sugestão", "Coletado em",
    "Levado pros seguidores?", "Erro",
]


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


def garantir_aba(cfg):
    meta = g(cfg, "GET", f"{SHEETS}/{cfg.sheet}",
             params={"fields": "sheets.properties.title"}).json()
    titulos = [s["properties"]["title"] for s in meta.get("sheets", [])]
    if FILA_ABA in titulos:
        return False
    g(cfg, "POST", f"{SHEETS}/{cfg.sheet}:batchUpdate",
      json={"requests": [{"addSheet": {"properties": {"title": FILA_ABA}}}]})
    g(cfg, "PUT", f"{SHEETS}/{cfg.sheet}/values/{aba_q(FILA_ABA)}!A1",
      params={"valueInputOption": "RAW"}, json={"values": [COLUNAS]})
    return True


def ler_fila(cfg):
    r = g(cfg, "GET", f"{SHEETS}/{cfg.sheet}/values/{aba_q(FILA_ABA)}!A1:AZ")
    linhas = r.json().get("values", [])
    if not linhas:
        return {}, []
    cab = {nome.strip(): i for i, nome in enumerate(linhas[0]) if nome.strip()}
    return cab, linhas[1:]


def ler_videos(cfg):
    """Mapa ID do video -> {'acao':..., 'legenda':...} da aba de videos."""
    r = g(cfg, "GET", f"{SHEETS}/{cfg.sheet}/values/{aba_q(VIDEOS_ABA)}!A1:AZ")
    linhas = r.json().get("values", [])
    if not linhas:
        return {}
    cab = {n.strip(): i for i, n in enumerate(linhas[0]) if n.strip()}
    for c in ("ID", "Ação"):
        if c not in cab:
            raise ErroAPI(f"A aba '{VIDEOS_ABA}' precisa da coluna '{c}'.")
    mapa = {}
    for linha in linhas[1:]:
        vid = celula(linha, cab, "ID")
        if vid:
            mapa[vid] = {"acao": celula(linha, cab, "Ação"),
                         "legenda": celula(linha, cab, "Legenda")}
    return mapa


def col_letra(i):
    s = ""
    i += 1
    while i:
        i, resto = divmod(i - 1, 26)
        s = chr(65 + resto) + s
    return s


def escrever(cfg, cab, linha_num, valores):
    """Grava so as colunas pedidas, na linha da planilha (1-based)."""
    dados = []
    for nome, valor in valores.items():
        if nome not in cab:
            continue
        dados.append({"range": f"{aba_q(FILA_ABA)}!{col_letra(cab[nome])}{linha_num}",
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
    criada = garantir_aba(cfg)
    cab, linhas = ler_fila(cfg)
    print(f"Planilha:  ok; aba '{FILA_ABA}' " + ("criada agora" if criada else "encontrada")
          + f", {len(linhas)} linha(s)")
    faltando = [c for c in ("Vídeo gerado", "Agendar para", "Media ID", "Erro") if c not in cab]
    if faltando:
        print(f"AVISO: colunas faltando na fila: {', '.join(faltando)}")
    videos = ler_videos(cfg)
    aprovados = sum(1 for v in videos.values() if v["acao"].strip().upper() == APROVADO)
    print(f"Vídeos:    {len(videos)} na aba '{VIDEOS_ABA}', {aprovados} com Ação = '{APROVADO}'")
    r = g(cfg, "GET", DRIVE, params={
        "q": f"'{cfg.pasta}' in parents and trashed = false",
        "fields": "files(name)", "pageSize": 1000})
    n = sum(1 for a in r.json().get("files", []) if a["name"].lower().endswith((".mp4", ".mov")))
    print(f"Drive:     ok; {n} video(s) na pasta")
    print(f"Agora:     {agora():%d/%m/%Y %H:%M} ({FUSO.key})")


def cmd_postar(cfg):
    garantir_aba(cfg)
    cab, linhas = ler_fila(cfg)
    for c in ("Vídeo gerado", "Agendar para", "Media ID", "Erro"):
        if c not in cab:
            sair(f"A aba '{FILA_ABA}' precisa da coluna '{c}'.")
    agora_ = agora()
    videos = ler_videos(cfg)
    pendentes = []
    for i, linha in enumerate(linhas, start=2):
        codigo = celula(linha, cab, "Vídeo gerado")
        quando_txt = celula(linha, cab, "Agendar para")
        if not codigo or not quando_txt:
            continue
        if celula(linha, cab, "Media ID") or celula(linha, cab, "Erro"):
            continue
        quando = ler_data(quando_txt)
        if quando is None:
            escrever(cfg, cab, i, {"Erro": f"Data invalida em 'Agendar para': {quando_txt}"})
            continue
        if quando > agora_:
            continue
        info = videos.get(codigo)
        if info is None:
            escrever(cfg, cab, i, {"Erro": f"{codigo} nao existe na aba '{VIDEOS_ABA}'"})
            continue
        if info["acao"].strip().upper() != APROVADO:
            print(f"Linha {i}: {codigo} no horario, mas Ação = '{info['acao']}' "
                  f"(precisa ser '{APROVADO}'); aguardando aprovacao")
            continue
        atraso_h = (agora_ - quando).total_seconds() / 3600
        if atraso_h > ATRASO_MAX_H:
            escrever(cfg, cab, i, {"Erro": f"Horario passou ha {atraso_h:.0f} h sem publicar; "
                                           "reagende em 'Agendar para' e apague este erro"})
            continue
        pendentes.append((quando, i, linha, info))
    pendentes.sort(key=lambda x: (x[0], x[1]))
    print(f"{agora_:%d/%m/%Y %H:%M}: {len(pendentes)} publicacao(oes) liberada(s) no horario")
    if not pendentes:
        return

    lim = ig(cfg, "GET", f"{cfg.ig_user}/content_publishing_limit", fields="config,quota_usage")
    d = (lim.get("data") or [{}])[0]
    livre = int(d.get("config", {}).get("quota_total", 0)) - int(d.get("quota_usage", 0))
    if livre <= 0:
        print("Cota da API esgotada; tenta na proxima rodada.")
        return

    for quando, num, linha, info in pendentes[:min(MAX_POR_RODADA, livre)]:
        codigo = celula(linha, cab, "Vídeo gerado")
        # A descricao vem da coluna Legenda da aba de videos (fonte unica para
        # todas as redes); a Legenda da fila so e usada se aquela estiver vazia.
        legenda = info["legenda"] or celula(linha, cab, "Legenda")
        estrategia = (celula(linha, cab, "Estratégia") or "MANUAL").upper()
        if estrategia not in ("MANUAL", "SS_PERFORMANCE"):
            estrategia = "MANUAL"
        print(f"Linha {num}: {codigo} (agendado {quando:%d/%m %H:%M})")
        try:
            arq = achar_video(cfg, codigo)
            media_id, link = publicar_reel_teste(cfg, arq["id"], legenda, estrategia)
        except ErroAPI as e:
            print(f"  ERRO: {e}")
            escrever(cfg, cab, num, {"Erro": f"{agora():%d/%m/%Y %H:%M} {e}"[:500]})
            continue
        valores = {"Media ID": media_id, "Postado em": f"{agora():%d/%m/%Y %H:%M}",
                   "Link": link}
        if not celula(linha, cab, "Estratégia"):
            valores["Estratégia"] = estrategia
        if not celula(linha, cab, "Legenda") and legenda:
            valores["Legenda"] = legenda
        escrever(cfg, cab, num, valores)
        print(f"  publicado: {media_id} {link}")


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
