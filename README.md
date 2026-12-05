# Legendador

Programa para Windows que transcreve, traduz e coloca legenda em vídeos. Gratuito, sem limite e sem marca d'água.

- **Transcrição:** [faster-whisper](https://github.com/SYSTRAN/faster-whisper), roda no próprio PC
- **Tradução:** Google Tradutor (precisa de internet)
- **Legenda no vídeo:** FFmpeg (gravada na imagem em .mp4, ou faixa liga/desliga em .mkv)
- **Editor de legenda:** tabela com tempos, original e tradução; ouvir o trecho, juntar, dividir, apagar, traduzir de novo
- **Legenda pronta:** grava no vídeo um .srt que você já tem, sem transcrever de novo

## Download (Windows, sem Python)

Baixe `Legendador-Windows.zip` na página [Releases](https://github.com/sabazord/legendador/releases/latest), extraia e abra `Legendador.exe`.
Se o Windows mostrar "O Windows protegeu o computador", clique em **Mais informações** > **Executar assim mesmo** (o programa não é assinado digitalmente).

O `.exe` é gerado e testado automaticamente pelo GitHub Actions a partir deste código ([workflow](.github/workflows/windows.yml)). Cada versão publicada traz o arquivo `.sha256` para conferir o download.

## Privacidade

- A transcrição roda só no seu PC.
- Para traduzir, o texto das falas é enviado ao Google Tradutor (HTTPS). Escolha "Não traduzir" para nada sair do PC (além do download do modelo, na primeira vez).
- O vídeo final não leva os metadados do original (por exemplo, a localização GPS gravada pelo celular).

## Rodar pelo código-fonte (com Python)

1. Baixe o repositório (Code > Download ZIP) e extraia numa pasta fixa.
2. Tenha o Python 3.12 instalado (marque "Add python.exe to PATH" no instalador).
3. Clique duas vezes em `Abrir Legendador.bat`. Na primeira vez ele instala os componentes.

Instruções completas em [LEIA-ME.txt](LEIA-ME.txt).
