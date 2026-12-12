# BVI 2.1 — integração da narração

## Implementado nesta etapa

- A resolução emocional deriva sempre do x-vector neutro. Direções são aceitas
  somente como vetor bruto Pure C validado (1024 `float32` little-endian); o
  condicionamento é normalizado para a magnitude original e limitado por um
  piso geométrico de cosseno configurado pela prioridade de fidelidade.
- Perfis emocionais dedicados, extraídos pelo preparador Pure C existente,
  prevalecem sobre direções genéricas. A autorização é explícita e a amostra
  deve pertencer à mesma voz selecionada.
- Perfis derivados permanecem no cache local privado, com identidade
  canônica, hash do vetor de saída, metadados versionados e gravação atômica.
- O perfil escolhido é carregado como voz global do servidor Pure C. A API HTTP
  upstream observada não aceita x-vector dinâmico validado por requisição; a
  implementação não inventa campos HTTP. Para narração longa, o perfil neural
  é resolvido uma vez para toda a execução. Estilos variáveis entre trechos
  produzem apenas mudanças de prosódia, evitando reiniciar o modelo por frase.
- Ganho limitado e pausas de fronteira realmente medidas são enviados como
  filtros FFmpeg. O alvo de ritmo só vira `atempo` quando há baseline e taxa
  gerada em WPM comparáveis; o fluxo atual não possui baseline WPM por perfil,
  então preserva a velocidade. Pitch só é alterado quando há F0 comparável e Rubber Band
  disponível; do contrário fica preservado. O WAV bruto nunca é sobrescrito.
- A masterização opcional usa medição e aplicação `loudnorm` em duas passagens,
  nominalmente -16 LUFS / -1 dBTP, e mantém o áudio de origem.
- A correção automática opcional usa apenas Parakeet TDT v3 ONNX INT8 já
  presente no editor. Procura um único segmento com omissões de pelo menos duas
  palavras e 25% do esperado, não supera 10% estimados de geração adicional e
  só seleciona a tentativa se o alinhamento Parakeet mostrar melhora. Caso
  contrário mantém o WAV original e reporta a limitação.

## Disponibilidade confirmada

- Inspecionada em 26/11/2026 a instalação local
  `AppData/Local/BFS/qwen3_tts/purec/bin/qwen_tts.exe` sem iniciar o modelo:
  a build anuncia `--load-voice`/`--xvector-only`, INT8 e Mixed CPU
  (Talker INT8 + Code Predictor INT4), mas não contém `presets/emovoice/dir_*.bin`.
  A detecção informa perfil carregado no início da sessão e não anuncia troca
  dinâmica de x-vector/emoção por requisição. O seed HTTP está validado para
  esta revisão específica do binário.
- Pure C continua com os identificadores `qwen3-tts-purec-int8` e
  `qwen3-tts-purec-mixed`; seus perfis são carregados por `--load-voice` e
  `--xvector-only`.
- As opções `--emotion` e `--emotion-strength` anunciadas pelo executável não
  são tratadas como steering por requisição para o modelo 0.6B.
- Direções genéricas só são consideradas disponíveis quando existem arquivos
  upstream compatíveis em `presets/emovoice/`. Quando ausentes, o resultado usa
  explicitamente o perfil neutro e os ajustes acústicos disponíveis.
- A troca global de condicionamento em uma próxima geração pode reiniciar o
  servidor, pois o perfil está ligado à sessão. Não há recarga por sentença em
  narrações longas.

## Teste de escuta local

Com uma referência autorizada e o runtime instalado:

```powershell
python scripts/testar_bvi_emocoes.py --voice "D:\caminho\voz.wav" `
  --output "$env:USERPROFILE\Documents\BVI_2_1" --authorized
```

O script cria `equilibrado/`, `turbo/` e `relatorio.json`. O texto é idêntico
entre estilos. O relatório registra o mecanismo efetivamente carregado, tempo,
RTF, intensidade aplicada e eventuais avisos; ele não declara qualidade
perceptiva. A comparação auditiva pertence ao proprietário.

## Limitações

- Sem direções upstream ou amostras emocionais dedicadas, não há transferência
  neural de emoção; o estilo recorre somente a prosódia acústica moderada.
- A integração atual não coleta um baseline WPM do perfil; o alvo de velocidade
  permanece informativo e não altera o áudio até existir medição comparável.
- O piso de cosseno limita mudança geométrica, não comprova identidade vocal
  perceptiva.
- Correção automática demanda uma verificação Parakeet adicional e pode ser
  substancialmente mais lenta que a síntese. A opção fica desativada por padrão.
- Pitch residual, eventos como risada e crossfade entre fonemas não são
  aplicados sem evidência/capacidade segura.
- O ambiente desta validação não possui `pytest`, NumPy, PySide6 nem Pillow;
  testes que exigem esses pacotes e validação da interface/runtime real não
  puderam ser executados aqui.
