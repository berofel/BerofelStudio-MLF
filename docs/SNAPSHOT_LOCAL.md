# BerofelStudio 0.10.0-alpha.5 — snapshot para revisão

Cópia do código em uso no Windows, incluindo o narrador e os recursos de
edição local. A branch contém uma captura do estado do checkout, com as
alterações locais incluídas. Os commits locais de desenvolvimento permanecem
no checkout original. Os relatórios anteriores são registros históricos.

## Preparação no Windows x64

- Use Python 3.12 x64. Execute `instalar_dependencias.bat` para preparar o editor
  e o FFmpeg. As dependências Python estão listadas em `requirements-core.txt`.
- Abra o editor com `ABRIR_BEROFELSTUDIO.bat`. Para diagnosticar o motor
  de áudio e vídeo, execute `VERIFICAR_MOTOR.bat`.
- Para Parakeet TDT v3 INT8/CPU, Silero VAD ONNX e dicionário PT-BR,
  use `INSTALAR_IA_OPCIONAL.bat`. A preparação baixa os ativos usados localmente.
- Para narração local com Qwen3-TTS Base 0.6B, use
  `INSTALAR_QWEN3_TTS_LOCAL.bat`. O ambiente e os pesos ficam fora do Git.
  Importe a própria referência vocal autorizada quando usar clonagem.
  Consulte [Qwen3 TTS local](QWEN3_TTS_LOCAL.md).
- Pure C Equilibrado e Turbo exigem um runtime compatível separado,
  compilado a partir do [projeto Pure C](https://github.com/gabriele-mastrapasqua/qwen3-tts).
  Consulte a [auditoria do runtime Windows](PUREC_WINDOWS_RUNTIME_LICENSE_AUDIT.md)
  para a revisão testada e as bibliotecas exigidas. O editor procura
  `qwen_tts.exe` em `%LOCALAPPDATA%\BFS\qwen3_tts\purec\bin` e os pesos
  do Base em `%LOCALAPPDATA%\BFS\qwen3_tts\model`. Aponte para outros
  caminhos por `BEROFEL_QWEN3_PUREC_EXE` e `BEROFEL_QWEN3_PUREC_MODEL`,
  quando necessário.
- Para Qwen de análise de texto, a instalação opcional está em
  `INSTALAR_QWEN_OPCIONAL.bat`.

## Testes e build

Na raiz, após preparar o ambiente do editor:

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
python -m unittest discover -s tests -q
python -m compileall -q berofel
```

A receita do instalador Windows é `scripts/build_windows_installer.ps1`
e exige o compilador oficial NSIS. Os arquivos desse build são gerados
localmente em `dist/`.

## Arquivos locais

A branch contém fontes, testes, scripts, receitas de instalação, requisitos,
documentação e a identidade visual do editor. Dados de voz e projetos,
modelos, runtimes binários, ambientes virtuais, caches, logs privados,
instaladores compilados e capturas de diagnóstico ficam no computador de
origem. Caminhos e nomes de amostras locais citados na documentação foram
omitidos na cópia para publicação. Algumas referências históricas descrevem
artefatos mantidos localmente.
