#!/usr/bin/env python3
"""
Radar Saúde RN–PB: Automação diária (segunda a sexta) de briefing executivo em áudio.
- Coleta feeds RSS (Google Alertas + portais oficiais/setoriais do RN e PB)
- Evita repetições em 2 camadas (histórico de URLs/títulos + memória dos episódios anteriores)
- Sintetiza roteiro executivo via Gemini API (máximo ~10 minutos)
- Gera áudio MP3 com voz neural PT-BR (edge-tts, gratuito)
- Atualiza página web (index.html) e feed de podcast (podcast.xml) para GitHub Pages
- Opcionalmente envia uma cópia do MP3 para o Google Drive
"""

import asyncio
import datetime
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import edge_tts
import feedparser
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from mutagen.mp3 import MP3

TZ_BRT = ZoneInfo("America/Fortaleza")
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config_feeds.json"
HISTORICO_PATH = BASE_DIR / "historico.json"
EPISODIOS_DIR = BASE_DIR / "episodios"
INDEX_HTML_PATH = BASE_DIR / "index.html"
PODCAST_XML_PATH = BASE_DIR / "podcast.xml"


def normalizar_texto(texto: str) -> str:
    if not texto:
        return ""
    texto = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii")
    texto = re.sub(r"[^a-z0-9\s]", " ", texto.lower())
    return re.sub(r"\s+", " ", texto).strip()


def limpar_html(texto: str) -> str:
    if not texto:
        return ""
    soup = BeautifulSoup(texto, "html.parser")
    limpo = soup.get_text(separator=" ", strip=True)
    return re.sub(r"\s+", " ", limpo).strip()


def gerar_hash_item(url: str, titulo: str) -> str:
    chave = f"{url.strip().lower()}|{normalizar_texto(titulo)[:120]}"
    return hashlib.sha256(chave.encode("utf-8")).hexdigest()[:24]


def carregar_json(caminho: Path, padrao: Any) -> Any:
    if not caminho.exists():
        return padrao
    with caminho.open("r", encoding="utf-8") as f:
        return json.load(f)


def salvar_json(caminho: Path, dados: Any) -> None:
    with caminho.open("w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2)


def obter_url_base(config: Dict[str, Any]) -> str:
    url_cfg = config.get("configuracoes", {}).get("url_base_site", "").strip().rstrip("/")
    if url_cfg:
        return url_cfg
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner}.github.io/{name}"
    return ""


def parse_data_entry(entry: Any) -> Optional[datetime.datetime]:
    for campo in ("published_parsed", "updated_parsed"):
        parsed = entry.get(campo)
        if parsed:
            try:
                return datetime.datetime(*parsed[:6], tzinfo=datetime.timezone.utc).astimezone(TZ_BRT)
            except Exception:
                pass
    for campo in ("published", "updated"):
        val = entry.get(campo)
        if val:
            try:
                dt = email.utils.parsedate_to_datetime(val)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                return dt.astimezone(TZ_BRT)
            except Exception:
                pass
    return None


def coletar_noticias(
    config: Dict[str, Any],
    historico: Dict[str, Any],
    agora_brt: datetime.datetime,
) -> List[Dict[str, Any]]:
    cfg = config["configuracoes"]
    # Na segunda-feira, amplia a janela para pegar novidades de sexta à tarde e fim de semana
    horas_janela = cfg["horas_janela_segunda"] if agora_brt.weekday() == 0 else cfg["horas_janela_padrao"]
    limite_tempo = agora_brt - datetime.timedelta(hours=horas_janela)

    palavras_chave = [normalizar_texto(p) for p in config.get("palavras_chave_filtro_feeds_gerais", [])]
    urls_vistas: Dict[str, str] = historico.get("urls_vistas", {})

    todos_feeds = config.get("feeds_google_alertas", []) + config.get("feeds_diretos", [])
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; RadarSaudeRNPB/1.0; +https://github.com)"
    }

    noticias: List[Dict[str, Any]] = []
    hashes_sessao = set()

    for feed_info in todos_feeds:
        url = (feed_info.get("url") or "").strip()
        nome = feed_info.get("nome", "Fonte")
        filtrar = bool(feed_info.get("filtrar_por_palavras_chave", False))

        if not url or url.startswith("COLAR_AQUI"):
            print(f"[PULADO] {nome}: URL ainda não configurada.")
            continue

        print(f"[COLETANDO] {nome}...")
        try:
            resp = requests.get(url, headers=headers, timeout=20)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
        except Exception as e:
            print(f"  [AVISO] Falha ao ler {nome}: {e}")
            continue

        adicionadas_feed = 0
        for entry in parsed.entries[:40]:
            titulo = limpar_html(entry.get("title", ""))
            resumo = limpar_html(entry.get("summary", "") or entry.get("description", ""))
            link = (entry.get("link") or "").strip()

            if not titulo or not link:
                continue

            dt_pub = parse_data_entry(entry)
            if dt_pub and dt_pub < limite_tempo:
                continue

            if filtrar:
                texto_norm = normalizar_texto(f"{titulo} {resumo}")
                if not any(pk in texto_norm for pk in palavras_chave):
                    continue

            item_hash = gerar_hash_item(link, titulo)
            if item_hash in urls_vistas or item_hash in hashes_sessao:
                continue

            hashes_sessao.add(item_hash)
            noticias.append({
                "hash": item_hash,
                "fonte": nome,
                "categoria": feed_info.get("categoria", "geral"),
                "titulo": titulo,
                "resumo": resumo[:600],
                "link": link,
                "data": dt_pub.strftime("%d/%m/%Y %H:%M") if dt_pub else agora_brt.strftime("%d/%m/%Y"),
            })
            adicionadas_feed += 1

        print(f"  -> {adicionadas_feed} itens novos.")

    # Limita volume máximo enviado ao modelo priorizando variedade de fontes
    return noticias[:80]


def gerar_roteiro_gemini(
    noticias: List[Dict[str, Any]],
    historico: Dict[str, Any],
    config: Dict[str, Any],
    agora_brt: datetime.datetime,
) -> Dict[str, Any]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Variável de ambiente GEMINI_API_KEY não configurada.")

    cfg = config["configuracoes"]
    modelo = cfg.get("modelo_gemini", "gemini-2.5-flash")
    max_palavras = int(cfg.get("max_palavras_roteiro", 1350))
    n_memoria = int(cfg.get("dias_memoria_episodios", 7))

    episodios_recentes = historico.get("episodios", [])[-n_memoria:]
    memoria_texto = ""
    if episodios_recentes:
        blocos_mem = []
        for ep in episodios_recentes:
            topicos = "; ".join(ep.get("topicos_cobertos", []))
            blocos_mem.append(
                f"- Data {ep.get('data_br')}: {ep.get('titulo')}\n"
                f"  Resumo: {ep.get('resumo_executivo')}\n"
                f"  Tópicos já cobertos: {topicos}"
            )
        memoria_texto = "\n".join(blocos_mem)
    else:
        memoria_texto = "Nenhum episódio anterior registrado ainda (esta é a primeira edição)."

    itens_texto = json.dumps(
        [
            {
                "id": idx + 1,
                "fonte": n["fonte"],
                "data": n["data"],
                "titulo": n["titulo"],
                "resumo": n["resumo"],
                "link": n["link"],
            }
            for idx, n in enumerate(noticias)
        ],
        ensure_ascii=False,
        indent=2,
    )

    data_extenso = agora_brt.strftime("%d/%m/%Y")
    dias_semana = [
        "segunda-feira", "terça-feira", "quarta-feira",
        "quinta-feira", "sexta-feira", "sábado", "domingo",
    ]
    dia_semana = dias_semana[agora_brt.weekday()]

    prompt = f"""
Você é um analista sênior de inteligência de mercado em saúde atuando no eixo Rio Grande do Norte (RN) e Paraíba (PB).
Hoje é {dia_semana}, {data_extenso}.

Sua tarefa é produzir o briefing executivo diário em áudio "Radar Saúde RN–PB" a partir das notícias coletadas abaixo.

=== MEMÓRIA DOS EPISÓDIOS ANTERIORES (PARA EVITAR REPETIÇÕES) ===
{memoria_texto}

=== NOTÍCIAS COLETADAS NO PERÍODO ===
{itens_texto}

=== REGRAS EDITORIAIS RIGOROSAS ===
1. FILTRAGEM DE RELEVÂNCIA:
   - Selecione apenas informações com impacto real no mercado de saúde do RN e da PB: saúde suplementar (Unimed, Hapvida, Humana, Rede D'Or, ANS), hospitais privados e filantrópicos (Hospital Rio Grande, Liga, Napoleão Laureano, São Lucas, Nossa Senhora das Neves, etc.), gestão pública do SUS (Sesap-RN, SES-PB, SMS Natal/João Pessoa), alta complexidade (oncologia, hematologia, hemoterapia, transplantes, leitos, regulação, contratualização), entidades médicas (Sinmed, Simed, CRM, Sindhosrn, Sindhospi) e portarias nacionais da ANS/MS com efeito direto nos serviços locais.
   - DESCARTE completamente ocorrências policiais, acidentes comuns, campanhas genéricas sem impacto gerencial, notas puramente partidárias ou notícias de outros estados sem repercussão no RN/PB.

2. ANTI-REPETIÇÃO (CRÍTICO):
   - Compare rigorosamente com a "MEMÓRIA DOS EPISÓDIOS ANTERIORES".
   - NÃO repita notícias ou fatos já cobertos nos dias anteriores.
   - Se um tema anterior tiver um DESDOBRAMENTO CONCRETO NOVO (nova decisão, novo valor, novo prazo, resposta oficial), faça apenas uma transição breve ("Em atualização ao tema de ontem...") e concentre-se exclusivamente no fato novo.
   - Consolide múltiplas matérias sobre o mesmo evento em um único comentário integrado.

3. FORMATO DO ROTEIRO DE ÁUDIO:
   - Escreva em português do Brasil natural, fluido para narração em voz alta.
   - ZERO markdown, ZERO asteriscos, ZERO colchetes, ZERO links ou símbolos técnicos no campo `roteiro_audio`. Escreva siglas com leitura fluida quando necessário (ex.: "S-E-S-A-P" ou "Sesap", "ANS", "SUS", "RN", "PB").
   - Tom sóbrio, analítico, objetivo, direto e baseado em evidências — sem hipérboles, sem clichês motivacionais, sem saudações exageradas.
   - Duração máxima absoluta: 10 minutos. Portanto, o `roteiro_audio` deve ter NO MÁXIMO {max_palavras} palavras (ideal entre 450 e 1.200 palavras, proporcional ao volume real de fatos relevantes do dia — nunca encha linguiça se o dia teve poucas novidades).
   - Estruture de forma orgânica nos blocos que tiverem conteúdo real (pule blocos sem novidade):
     * Abertura curta com a data e os destaques do dia.
     * Saúde Suplementar e Rede Privada (RN e PB).
     * Gestão Pública, SUS e Alta Complexidade.
     * Entidades Médicas, Regulação e Ambiente de Negócios.
     * Síntese Estratégica final (2 a 3 frases sobre o principal ponto de atenção para gestores).

4. SE NÃO HOUVER NENHUMA NOTÍCIA RELEVANTE NOVA:
   - Defina `tem_conteudo_relevante` como `false` e escreva um `roteiro_audio` curto (~60 palavras) informando objetivamente que não houve fatos relevantes novos no radar do mercado de saúde RN–PB desde a edição anterior.

Retorne EXCLUSIVAMENTE um objeto JSON válido seguindo exatamente esta estrutura:
{{
  "tem_conteudo_relevante": true,
  "titulo_episodio": "Radar Saúde RN–PB ({data_extenso}): resumo curto em até 12 palavras",
  "resumo_executivo": "Texto conciso de 3 a 5 linhas com os principais fatos do dia para leitura rápida e memória futura.",
  "topicos_cobertos": ["tópico 1 resumido", "tópico 2 resumido"],
  "roteiro_audio": "Texto completo pronto para leitura em voz alta, sem markdown.",
  "fontes_utilizadas_ids": [1, 3, 5]
}}
""".strip()

    import time

    client = genai.Client(api_key=api_key)
    esperas = [20, 40, 60, 90, 120]
    for tentativa, espera in enumerate(esperas, start=1):
        try:
            response = client.models.generate_content(
                model=modelo,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.3,
                ),
            )
            break
        except Exception as e:
            erro_str = str(e)
            if ("503" in erro_str or "429" in erro_str or "UNAVAILABLE" in erro_str) and tentativa < len(esperas):
                print(f"[AVISO] API ocupada (tentativa {tentativa}/{len(esperas)}). Aguardando {espera}s...")
                time.sleep(espera)
            else:
                raise

    dados = json.loads(response.text)

    # Garantia dura de tamanho máximo do roteiro (~10 min)
    palavras = dados.get("roteiro_audio", "").split()
    if len(palavras) > max_palavras:
        dados["roteiro_audio"] = " ".join(palavras[:max_palavras]) + "."

    # Mapeia fontes utilizadas
    ids_usados = set(dados.get("fontes_utilizadas_ids", []))
    fontes_utilizadas = []
    for idx, n in enumerate(noticias):
        if (idx + 1) in ids_usados:
            fontes_utilizadas.append({
                "titulo": n["titulo"],
                "fonte": n["fonte"],
                "link": n["link"],
            })
    dados["fontes_utilizadas"] = fontes_utilizadas
    return dados


async def sintetizar_audio_edge(texto: str, caminho_saida: Path, voz: str, velocidade: str) -> None:
    communicate = edge_tts.Communicate(texto, voice=voz, rate=velocidade)
    await communicate.save(str(caminho_saida))


def gerar_audio_mp3(texto: str, caminho_saida: Path, config: Dict[str, Any]) -> int:
    cfg = config["configuracoes"]
    voz = cfg.get("voz_tts", "pt-BR-AntonioNeural")
    velocidade = cfg.get("velocidade_voz", "+5%")

    EPISODIOS_DIR.mkdir(parents=True, exist_ok=True)
    asyncio.run(sintetizar_audio_edge(texto, caminho_saida, voz, velocidade))

    audio = MP3(str(caminho_saida))
    duracao_seg = int(round(audio.info.length))
    print(f"[ÁUDIO] Gerado {caminho_saida.name} ({duracao_seg // 60:02d}:{duracao_seg % 60:02d})")
    return duracao_seg


def enviar_para_google_drive_opcional(caminho_mp3: Path) -> Optional[str]:
    folder_id = os.environ.get("GOOGLE_DRIVE_FOLDER_ID", "").strip()
    sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not folder_id or not sa_json:
        return None

    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload

        info = json.loads(sa_json)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/drive.file"]
        )
        service = build("drive", "v3", credentials=creds)
        metadata = {"name": caminho_mp3.name, "parents": [folder_id]}
        media = MediaFileUpload(str(caminho_mp3), mimetype="audio/mpeg", resumable=True)
        arquivo = service.files().create(body=metadata, media_body=media, fields="id, webViewLink").execute()
        print(f"[DRIVE] Cópia enviada para Google Drive: {arquivo.get('webViewLink')}")
        return arquivo.get("webViewLink")
    except Exception as e:
        print(f"[AVISO] Não foi possível enviar cópia para o Google Drive: {e}")
        return None


def limpar_arquivos_antigos(historico: Dict[str, Any], config: Dict[str, Any], agora_brt: datetime.datetime) -> None:
    dias_urls = int(config["configuracoes"].get("dias_retencao_urls", 21))
    dias_mp3 = int(config["configuracoes"].get("dias_retencao_mp3", 45))

    limite_urls = (agora_brt - datetime.timedelta(days=dias_urls)).strftime("%Y-%m-%d")
    urls_vistas = historico.get("urls_vistas", {})
    historico["urls_vistas"] = {k: v for k, v in urls_vistas.items() if v >= limite_urls}

    limite_mp3 = (agora_brt - datetime.timedelta(days=dias_mp3)).strftime("%Y-%m-%d")
    episodios_mantidos = []
    for ep in historico.get("episodios", []):
        if ep.get("data_iso", "") < limite_mp3:
            arq = BASE_DIR / ep.get("arquivo_audio", "")
            if arq.exists() and arq.is_file():
                arq.unlink()
        else:
            episodios_mantidos.append(ep)
    historico["episodios"] = episodios_mantidos


def formatar_duracao(segundos: int) -> str:
    m, s = divmod(max(0, int(segundos)), 60)
    return f"{m:02d}:{s:02d}"


def gerar_index_html(historico: Dict[str, Any], config: Dict[str, Any]) -> None:
    cfg = config["configuracoes"]
    titulo_site = html.escape(cfg.get("titulo_site", "Radar Saúde RN–PB"))
    subtitulo_site = html.escape(cfg.get("subtitulo_site", ""))
    episodios = list(reversed(historico.get("episodios", [])))

    if episodios:
        atual = episodios[0]
        fontes_atual_html = "".join(
            f'<li><a href="{html.escape(f["link"])}" target="_blank" rel="noopener">'
            f'{html.escape(f["titulo"])}</a> <span class="fonte-tag">{html.escape(f["fonte"])}</span></li>'
            for f in atual.get("fontes_utilizadas", [])
        )
        bloco_atual = f"""
        <section class="card destaque">
          <div class="meta">
            <span class="badge">Edição mais recente</span>
            <span>{html.escape(atual["data_br"])} &middot; {formatar_duracao(atual["duracao_seg"])}</span>
          </div>
          <h2>{html.escape(atual["titulo"])}</h2>
          <audio id="player-principal" controls preload="metadata" src="{html.escape(atual["arquivo_audio"])}"></audio>
          <div class="controles-velocidade">
            <span>Velocidade:</span>
            <button onclick="setSpeed(1)">1.0x</button>
            <button onclick="setSpeed(1.25)">1.25x</button>
            <button onclick="setSpeed(1.5)">1.5x</button>
            <button onclick="setSpeed(1.75)">1.75x</button>
            <a class="download-btn" href="{html.escape(atual["arquivo_audio"])}" download>Baixar MP3</a>
          </div>
          <p class="resumo">{html.escape(atual["resumo_executivo"])}</p>
          {f'<details><summary>Fontes consultadas ({len(atual.get("fontes_utilizadas", []))})</summary><ul class="fontes">{fontes_atual_html}</ul></details>' if fontes_atual_html else ''}
        </section>
        """
    else:
        bloco_atual = """
        <section class="card destaque">
          <h2>Aguardando a primeira edição</h2>
          <p class="resumo">A automação está configurada para rodar de segunda a sexta às 06h00 (horário de Brasília). Assim que o primeiro briefing for gerado, o player aparecerá aqui.</p>
        </section>
        """

    cards_arquivo = []
    for ep in episodios[1:31]:
        fontes_ep_html = "".join(
            f'<li><a href="{html.escape(f["link"])}" target="_blank" rel="noopener">'
            f'{html.escape(f["titulo"])}</a> <span class="fonte-tag">{html.escape(f["fonte"])}</span></li>'
            for f in ep.get("fontes_utilizadas", [])
        )
        cards_arquivo.append(f"""
        <article class="card">
          <div class="meta">
            <span>{html.escape(ep["data_br"])} &middot; {formatar_duracao(ep["duracao_seg"])}</span>
          </div>
          <h3>{html.escape(ep["titulo"])}</h3>
          <audio controls preload="none" src="{html.escape(ep["arquivo_audio"])}"></audio>
          <p class="resumo">{html.escape(ep["resumo_executivo"])}</p>
          {f'<details><summary>Fontes ({len(ep.get("fontes_utilizadas", []))})</summary><ul class="fontes">{fontes_ep_html}</ul></details>' if fontes_ep_html else ''}
        </article>
        """)

    arquivo_html = "\n".join(cards_arquivo) if cards_arquivo else '<p class="vazio">Nenhum episódio anterior no arquivo.</p>'

    pagina = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{titulo_site}</title>
  <link rel="alternate" type="application/rss+xml" title="{titulo_site} (Podcast)" href="podcast.xml" />
  <style>
    :root {{
      --bg: #f6f7f9;
      --surface: #ffffff;
      --text: #161c24;
      --muted: #5a6573;
      --accent: #1d4ed8;
      --border: #e2e8f0;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.55;
    }}
    .container {{
      max-width: 760px;
      margin: 0 auto;
      padding: 28px 18px 60px;
    }}
    header {{
      margin-bottom: 24px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 16px;
    }}
    header h1 {{
      margin: 0 0 6px;
      font-size: 1.7rem;
      letter-spacing: -0.02em;
    }}
    header p {{
      margin: 0;
      color: var(--muted);
      font-size: 0.95rem;
    }}
    .rss-link {{
      display: inline-block;
      margin-top: 10px;
      font-size: 0.85rem;
      color: var(--accent);
      text-decoration: none;
      font-weight: 600;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 20px;
      margin-bottom: 16px;
    }}
    .card.destaque {{
      border-left: 4px solid var(--accent);
    }}
    .meta {{
      display: flex;
      align-items: center;
      gap: 10px;
      font-size: 0.82rem;
      color: var(--muted);
      margin-bottom: 8px;
    }}
    .badge {{
      background: #e8efff;
      color: var(--accent);
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 999px;
    }}
    h2, h3 {{
      margin: 0 0 12px;
      font-size: 1.15rem;
      line-height: 1.35;
    }}
    audio {{
      width: 100%;
      margin: 8px 0 10px;
    }}
    .controles-velocidade {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      margin-bottom: 12px;
      font-size: 0.82rem;
      color: var(--muted);
    }}
    .controles-velocidade button {{
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--text);
      border-radius: 6px;
      padding: 4px 8px;
      cursor: pointer;
      font-size: 0.8rem;
    }}
    .controles-velocidade button:hover {{
      border-color: var(--accent);
      color: var(--accent);
    }}
    .download-btn {{
      margin-left: auto;
      font-size: 0.82rem;
      color: var(--accent);
      text-decoration: none;
      font-weight: 600;
    }}
    .resumo {{
      margin: 8px 0 0;
      font-size: 0.94rem;
      color: #2b3440;
    }}
    details {{
      margin-top: 12px;
      font-size: 0.86rem;
    }}
    summary {{
      cursor: pointer;
      color: var(--muted);
      font-weight: 600;
    }}
    .fontes {{
      margin: 8px 0 0;
      padding-left: 18px;
    }}
    .fontes li {{
      margin-bottom: 5px;
    }}
    .fontes a {{
      color: var(--text);
      text-decoration: underline;
    }}
    .fonte-tag {{
      color: var(--muted);
      font-size: 0.8rem;
    }}
    .secao-titulo {{
      font-size: 0.9rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
      margin: 28px 0 12px;
    }}
    .vazio {{
      color: var(--muted);
      font-size: 0.9rem;
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>{titulo_site}</h1>
      <p>{subtitulo_site}</p>
      <a class="rss-link" href="podcast.xml">Assinar via Feed de Podcast (RSS / Apple Podcasts)</a>
    </header>

    {bloco_atual}

    <div class="secao-titulo">Edições anteriores</div>
    {arquivo_html}
  </div>

  <script>
    function setSpeed(rate) {{
      const player = document.getElementById('player-principal');
      if (player) {{
        player.playbackRate = rate;
      }}
    }}
  </script>
</body>
</html>
"""
    INDEX_HTML_PATH.write_text(pagina, encoding="utf-8")


def garantir_capa_podcast() -> None:
    import struct
    import zlib

    capa_path = BASE_DIR / "capa.png"
    if capa_path.exists():
        return
    largura, altura = 1400, 1400
    raw_rows = bytearray()
    for y in range(altura):
        raw_rows.append(0)
        if 520 <= y <= 880:
            raw_rows.extend(b"\x1d\x4e\xd8" * largura)
        else:
            raw_rows.extend(b"\x0f\x17\x2a" * largura)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack("!IIBBBBB", largura, altura, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")
    capa_path.write_bytes(png)


def gerar_podcast_xml(historico: Dict[str, Any], config: Dict[str, Any]) -> None:
    garantir_capa_podcast()
    cfg = config["configuracoes"]
    titulo_site = html.escape(cfg.get("titulo_site", "Radar Saúde RN–PB"))
    subtitulo_site = html.escape(cfg.get("subtitulo_site", ""))
    url_base = obter_url_base(config) or "https://rdas-hub.github.io/radar-saude-rn-pb"
    feed_url = html.escape(f"{url_base}/podcast.xml")
    capa_url = html.escape(f"{url_base}/capa.png")

    itens_xml = []
    for ep in reversed(historico.get("episodios", [])[-30:]):
        audio_rel = ep["arquivo_audio"]
        audio_url = f"{url_base}/{audio_rel}"
        arq_path = BASE_DIR / audio_rel
        tamanho = arq_path.stat().st_size if arq_path.exists() else 0
        pub_rfc = ep.get("pub_rfc2822", email.utils.format_datetime(datetime.datetime.now(TZ_BRT)))
        itens_xml.append(f"""    <item>
      <title>{html.escape(ep["titulo"])}</title>
      <description>{html.escape(ep["resumo_executivo"])}</description>
      <pubDate>{pub_rfc}</pubDate>
      <guid isPermaLink="false">{html.escape(ep["data_iso"])}</guid>
      <enclosure url="{html.escape(audio_url)}" length="{tamanho}" type="audio/mpeg" />
      <itunes:duration>{formatar_duracao(ep["duracao_seg"])}</itunes:duration>
      <itunes:explicit>false</itunes:explicit>
    </item>""")

    link_site = html.escape(url_base)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{titulo_site}</title>
    <link>{link_site}</link>
    <atom:link href="{feed_url}" rel="self" type="application/rss+xml" />
    <description>{subtitulo_site}</description>
    <language>pt-br</language>
    <itunes:author>Radar Saúde RN–PB</itunes:author>
    <itunes:owner>
      <itunes:name>Radar Saúde RN–PB</itunes:name>
      <itunes:email>bot@radar-saude-rn-pb.local</itunes:email>
    </itunes:owner>
    <itunes:image href="{capa_url}" />
    <itunes:category text="News">
      <itunes:category text="Business News" />
    </itunes:category>
    <itunes:explicit>false</itunes:explicit>
{chr(10).join(itens_xml)}
  </channel>
</rss>
"""
    PODCAST_XML_PATH.write_text(xml, encoding="utf-8")


def main() -> None:
    agora_brt = datetime.datetime.now(TZ_BRT)
    forcar = os.environ.get("FORCE_RUN", "false").lower() == "true"

    if agora_brt.weekday() >= 5 and not forcar:
        print(f"[INFO] Hoje é fim de semana ({agora_brt.strftime('%d/%m/%Y')}). Execução ignorada.")
        sys.exit(0)

    config = carregar_json(CONFIG_PATH, {})
    historico = carregar_json(
        HISTORICO_PATH,
        {"ultima_execucao": None, "urls_vistas": {}, "episodios": []},
    )

    data_iso = agora_brt.strftime("%Y-%m-%d")
    data_br = agora_brt.strftime("%d/%m/%Y")

    # Evita duplicar episódio no mesmo dia, exceto se forçado manualmente
    if any(ep.get("data_iso") == data_iso for ep in historico.get("episodios", [])) and not forcar:
        print(f"[INFO] Episódio de {data_br} já foi gerado hoje.")
        sys.exit(0)

    noticias = coletar_noticias(config, historico, agora_brt)
    print(f"[RESUMO COLETA] Total de itens inéditos coletados: {len(noticias)}")

    if not noticias:
        print("[INFO] Nenhum item novo encontrado nos feeds. Atualizando página e encerrando.")
        gerar_index_html(historico, config)
        gerar_podcast_xml(historico, config)
        sys.exit(0)

    resultado = gerar_roteiro_gemini(noticias, historico, config, agora_brt)
    roteiro = resultado.get("roteiro_audio", "").strip()
    if not roteiro:
        raise RuntimeError("Gemini não retornou roteiro de áudio válido.")

    nome_mp3 = f"radar-saude-{data_iso}.mp3"
    caminho_mp3 = EPISODIOS_DIR / nome_mp3
    duracao_seg = gerar_audio_mp3(roteiro, caminho_mp3, config)

    # Atualiza memória de URLs vistas (para não reprocessar notícias já lidas)
    for n in noticias:
        historico["urls_vistas"][n["hash"]] = data_iso

    # Substitui caso já exista episódio com a mesma data (em caso de reexecução forçada)
    historico["episodios"] = [ep for ep in historico["episodios"] if ep.get("data_iso") != data_iso]
    historico["episodios"].append({
        "data_iso": data_iso,
        "data_br": data_br,
        "pub_rfc2822": email.utils.format_datetime(agora_brt),
        "titulo": resultado.get("titulo_episodio", f"Radar Saúde RN–PB ({data_br})"),
        "resumo_executivo": resultado.get("resumo_executivo", ""),
        "topicos_cobertos": resultado.get("topicos_cobertos", []),
        "arquivo_audio": f"episodios/{nome_mp3}",
        "duracao_seg": duracao_seg,
        "fontes_utilizadas": resultado.get("fontes_utilizadas", []),
    })
    historico["ultima_execucao"] = agora_brt.isoformat()

    limpar_arquivos_antigos(historico, config, agora_brt)
    salvar_json(HISTORICO_PATH, historico)

    gerar_index_html(historico, config)
    gerar_podcast_xml(historico, config)

    # Cópia opcional para o Google Drive (se secrets estiverem configuradas)
    enviar_para_google_drive_opcional(caminho_mp3)

    print("[CONCLUÍDO] Briefing gerado e página atualizada com sucesso.")


if __name__ == "__main__":
    main()
