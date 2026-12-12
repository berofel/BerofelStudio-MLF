# BVI 3.1 — atuação e entonação por trecho

O BVI 3.1 é uma integração opcional ao fluxo de narração existente. O modo
`off` mantém o caminho anterior. `automatic` usa o diretor PT-BR BVI 3 e
`manual` permite estilos/atos aplicados a trechos selecionados. As seleções
usam offsets Unicode Python; mudar o roteiro descarta as diretivas da sessão.

## Estado técnico

* A síntese continua no Qwen3-TTS Base 0.6B Pure C Equilibrado ou Turbo.
* Cada unidade de texto passa pelo serviço de narração já existente, pelo
  resolver de perfil já existente e pelo manifesto de segmentos v2.
* A curva acústica é calculada sobre o WAV bruto pelo YIN do BVI 3. A alteração
  de pitch só é mantida quando o FFmpeg instalado aplica o efeito e a medição
  posterior encontra deslocamento na direção pedida. A sonda de tons não prova
  que uma voz real soe emocional ou natural.
* O FFmpeg empacotado passou a sonda dinâmica de 150 Hz, +3/-3 semitons, duração
  exata e tolerância de 5 Hz. O fallback `static_phrase` só será usado quando a
  sonda dinâmica falhar; não representa contorno dentro da fala.
* A build local ainda não tem os vetores emocionais upstream. Assim, o resolver
  registra `neutral_fallback`; o BVI 3.1 continua com entonação acústica, ganho
  moderado e pausa. Isso não deve ser descrito como emoção neural ativa.
* Alinhamento por palavra não é presumido. Sem alinhamento confiável, não há
  acento localizado por palavra; a curva aplicada é ampla sobre regiões
  vozeadas. Taxa de fala global não é aplicada sem baseline comparável.
* WER/ASR só é declarado após execução do Parakeet existente. Nenhuma transcrição
  sintética é usada como evidência.

## Vetores emocionais privados

Não estão incluídos no repositório nem no instalador. O ambiente de trabalho
não tinha os arquivos e a tentativa de rede foi bloqueada pelo sandbox. Após
revisar licenças e compatibilidade da build local, instale os seis arquivos
somente em uma pasta local privada e configure
`BEROFEL_QWEN3_PUREC_EMOTION_DIR`. O importador recusa bytes que não tenham os
hashes Git blob fixados em `emotion_assets.py`:

```powershell
python -m berofel.services.voice_intelligence.bvi31.emotion_assets `
  "C:\caminho\privado\emovoice" --local "C:\caminho\com\os\arquivos"
```

Arquivos esperados: `dir_joy.bin`, `dir_sad.bin`, `dir_ang.bin`,
`dir_fear.bin`, `dir_surprise.bin`, `dir_disgust.bin`. O manifesto calcula
SHA-256 local. Não publique gravações, perfis, vetores derivados nem esse cache.
Os arquivos de direção não são redistribuídos pelo BerofelStudio nesta versão:
licença individual e compatibilidade perceptiva com o encoder instalado não
foram comprovadas.

## Avaliação manual A/B/C

Com o Qwen Pure C instalado, Python correto e uma amostra autorizada, execute:

```powershell
python scripts/bvi31_demo.py --voice "C:\caminho\voz_autorizada.wav" `
  --plan "C:\caminho\demo_plan.json" --out "C:\BVI31_demo" `
  --engine qwen3-tts-purec-int8
```

O script grava A (neutro), B (perfis neurais por unidade) e C (atuação mais
DSP) em diretório novo, sem autoplay. Se os ativos ou a seed do runtime não
estiverem disponíveis, registra B como bloqueado, sem produzir amostras falsas.
Equilibrado e Turbo podem ser testados separadamente. A aprovação de emoção,
identidade vocal e naturalidade depende da escuta do proprietário; os relatórios
acústicos são proxies, não MOS nem fidelidade perceptiva.

## Testes

```powershell
python -m unittest discover -s tests -v
python -m pytest -q
python -m compileall -q berofel
git diff --check
```

Os testes com FFmpeg usam o executável empacotado quando presente. Os testes
unitários e a sonda de sinal não validam atuação vocal real.
