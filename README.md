# Radar Saúde RN–PB (Briefing Diário em Áudio)

Sistema automatizado gratuito que coleta notícias do mercado de saúde no Rio Grande do Norte e na Paraíba, elimina repetições comparando com os episódios anteriores, gera um áudio executivo de até 10 minutos (segunda a sexta, às 06h00) e publica automaticamente em uma página web e feed de podcast.

## O que já está pronto neste pacote
- `gerar_briefing.py`: script completo (coleta RSS, filtro anti-ruído, memória anti-repetição em 2 camadas, síntese via Gemini API, narração neural PT-BR via Edge-TTS, geração do site `index.html` e do feed `podcast.xml`, além de upload opcional para Google Drive).
- `.github/workflows/briefing_diario.yml`: agendador automático (segunda a sexta, 06h00 BRT) + botão de teste manual.
- `config_feeds.json`: feeds oficiais (Sebrae RN/PB, Governos RN/PB, Ministério da Saúde, ANS, Coren-RN/PB) já preenchidos + espaços para colar os 4 links RSS do Google Alertas.
- `historico.json`: banco de memória local para evitar repetição de notícias e assuntos entre episódios.

## Configuração rápida (10 minutos)
Consulte o **Guia de Instalação Rápida** salvo na pasta `Radar Saúde RN-PB` do seu Google Drive.
