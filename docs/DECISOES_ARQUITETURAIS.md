# Decisões arquiteturais

Registros de decisões confirmadas pelo código atual. Uma decisão não substitui os testes descritos em `VALIDACAO_010_ALPHA1_LOCAL.md`.

## Berofel FX — Presets declarativos no compositor compartilhado

A sequência canônica guarda a pilha em `Clip.fx`. Âncoras de fonte mantêm fase em recortes e janelas. O catálogo controla as operações e o FFmpeg aplica somente filtros detectados e parâmetros validados. Janelas de prévia e exportação chamam o mesmo compositor e podem inserir um preroll local para transições e filtros com memória. A transição na junção usa o último quadro de saída para preservar trims, duração e sincronização. A prévia usa proxies e cache localizado de quadros. Vulkan é opt-in após teste de equivalência, com CPU disponível. [Contrato, testes e limites](BEROFEL_FX_ENGINE.md).

## ADR-001 — Um único modelo de sequência e conversão de tempo

- **Estado:** Aceita para a linha 0.10.0-alpha.1.
- **Decisão:** `core.project.Project` e seus `Clip` são a sequência canônica. Operações de corte/trim/speed são não destrutivas e registradas como estado do projeto. Tempos Whisper são relativos à fonte; conversões para a timeline usam `timeline_start`, `start` e `speed` no código do editor.
- **Motivo:** cortes de IA, edição manual, legendas e render devem atuar sobre a mesma sequência e manter os originais intactos.
- **Consequências:** Qwen retorna IDs contíguos de palavra; `qwen_removal_interval` valida e associa os timestamps existentes do Whisper; aprovação é uma ação separada.
- **Evidência:** `core/project.py`, `services/ai_pipeline.py`, `services/batch_editing.py`, `services/subtitles.py`; testes `test_ai_pipeline.py`, `test_batch_editing_09.py`, `test_modular_actions.py`.
- **Limite:** ainda falta playback humano de mídia longa real e revisão editorial do Qwen em fala real.

## ADR-002 — Grafo de composição compartilhado por prévia e exportação

- **Estado:** Aceita para a linha 0.10.0-alpha.1.
- **Decisão:** `services/export_multitrack.py::_graph_and_inputs` permanece como fonte do filtergraph. `services/preview_pipeline.py` prepara janelas locais e chama esse grafo; `services/export_multitrack.py::export_project` usa o mesmo grafo para o arquivo final.
- **Motivo:** geometria, camadas, efeitos e mix não devem divergir por manter motores independentes.
- **Consequências:** preview pode reduzir resolução e trabalhar em janelas limitadas, mas conserva a composição. A opção MP4 de reserva usa `export_project`, não outro compositor.
- **Evidência:** imports/calls em `services/preview_pipeline.py`, `services/export_multitrack.py`, `ui/live_preview.py` e `ui/window.py`; testes de preview/export em `test_preview_092_many_cuts.py`.
- **Limite:** o teste de 80 minutos usa sequência e arquivos sintéticos; a gravação real do usuário ainda é necessária para validar sincronismo perceptivo.

## ADR-003 — IA textual não é dona do relógio da timeline

- **Estado:** Aceita para a linha 0.10.0-alpha.1.
- **Decisão:** Faster-Whisper é a fonte dos tempos de palavra. Qwen recebe apenas `{id,text}` e retorna grupos de IDs a remover. O editor calcula intervalos com as palavras Whisper, margens, validação de continuidade e proteções de conteúdo.
- **Motivo:** evitar timestamps inventados pelo modelo e reduzir prompt a texto, com inferência local em lotes/cache.
- **Consequências:** o worker Qwen não recebe mídia nem timestamps; os cortes continuam sugestões desmarcadas até aprovação. O modelo pode analisar contexto com sobreposição sem reprocessar áudio.
- **Evidência:** `services/ai_pipeline.py::qwen_removal_interval`, `services/ai_worker.py::_qwen_prompt`, `docs/FLUXO_QWEN_TEXTO_E_TIMESTAMPS.md`.
- **Limite:** resultado sintético demonstra transporte/JSON e não prova precisão semântica em vídeos reais.

## ADR-004 — Modelo único Qwen3-TTS Base local com backend experimental opt-in

- **Estado:** Aceita para a diretriz 0.10.0-alpha.1.
- **Decisão:** somente `Qwen/Qwen3-TTS-12Hz-0.6B-Base` gera e clona voz. O backend oficial Python float32 roda em CPU em um worker persistente por sessão e permanece padrão/fallback. Para narração rápida, há um adaptador nativo Q4_0 misto opcional, não incluído na instalação padrão, com perfis experimentais Turbo (6 threads) e Equilibrado (8 threads); ambos usam x-vector cacheado do mesmo modelo Base. Perfis oficiais guardam referência privada e transcrição; `create_voice_clone_prompt` usa cache versionado NPZ sem pickle, validado por fingerprint do modelo, áudio e transcrição. Pocket TTS e outros tamanhos/modelos não fazem parte da rota ativa.
- **Motivo:** um único contrato de modelo atende perfis preparados e clonagem detalhada, elimina seleção de backends incompatíveis e permite funcionamento local offline após a preparação.
- **Consequências:** cada backend carrega o modelo ao ser selecionado e o mantém no processo durante seu uso; o alternador de perfis encerra o processo nativo por EOF para evitar espera inútil. O oficial reutiliza o prompt de clonagem ICL; o nativo reutiliza o x-vector. Perfis e áudios originais continuam no computador do usuário e nunca são enviados.
- **Evidência:** `services/narration_service.py`, `services/qwen3_tts_local.py`, `services/qwen3_tts_worker.py`, `services/qwen3_native_tts.py`, `services/voice_profiles.py`; benchmarks Windows em `docs/BENCHMARK_QWEN3_TTS_20261118.md` e `docs/QWEN3_TURBO_EXPERIMENT_20261119.md`; fluxo Qt em `scripts/validar_fluxo_qwen3_editor.py`; geração real offline pelos dois perfis nativos e oficial.
- **Limites:** Q4 Turbo/Equilibrado são experimentais e a qualidade ainda depende de comparação auditiva. O backend nativo validado usa x-vector sem ICL; clonagem detalhada segue no oficial. A quantização dinâmica INT8 do PyTorch foi medida, mas não é ativada; INT4 dinâmico falhou na API instalada. Streaming incremental está habilitado somente na prévia do nativo. Os testes não comprovam reprodução audível por alto-falantes nem firewall de rede bloqueada.

## ADR-005 — Roteiro multivozes como dados do projeto e síntese por lotes

- **Estado:** Implementado parcialmente na branch `feat/qwen3-multivoice-narration`.
- **Decisão:** Berofel Script V1 é interpretado deterministicamente em Python, cada fala mantém ID independente do número, e seus WAVs/estados ficam em JSON versionado no projeto com checkpoint incremental. A fila é serial e agrupada pelo perfil salvo; os clips são criados na camada do roteiro na ordem numérica. O exportador WAV existente renderiza o roteiro completo.
- **Motivo:** corrigir uma frase não deve invalidar outras; arquivos e dados precisam sobreviver a cancelamento, fechamento e reabertura do projeto.
- **Consequências:** cache separado por texto, referência, backend, threads e identidade dos arquivos de runtime/modelo; arquivos existentes são preservados após regeneração ou remoção de um bloco.
- **Limite técnico:** Pure C fixa o x-vector no servidor durante o startup (`--load-voice`) e não aceita embedding por requisição. A fila reutiliza o processo dentro de cada lote, mas troca de personagem reinicia o servidor/modelo. “Uma carga de modelo para todo o roteiro” continua bloqueado pelo contrato do runtime instalado; múltiplas instâncias simultâneas violariam a meta de RAM do PC de referência.
- **Evidência:** `services/multivoice_narration.py`, `ui/multivoice_panel.py`, `ui/window.py`, `core/project.py`, `docs/NARRACAO_MULTIVOZES.md`. O documento registra uma execução histórica de 100 falas com as V IDs compartilhando a única referência local; isso não mede troca de identidade vocal. Nesta revisão, o smoke Qt reproduzido executou duas falas iguais (uma inferência e um cache hit) nos backends Pure C e Native Q4 e verificou timeline, round-trip e WAV/MP4. Há um teste de orquestração sintético 70/20/10 que gera 100 WAVs e regenera apenas a fala 047. O validador offline agora aceita `--profile-v3` para executar o caso Qwen real de 100 falas, mas esse caso ainda não foi executado porque só há uma gravação autorizada distinta no computador.

## ADR-006 — Perfil de amostragem experimental do Qwen

- **Estado:** Implementado como opção explícita, não padrão.
- **Decisão:** `steady` mantém os parâmetros históricos (Pure C: temperature 0.50, top-k 50, top-p 1.0, repetition penalty 1.05; worker Python conserva a chamada histórica sem parâmetros extras). `natural` é uma variante de comparação (Pure C: temperature 0.65; Python: temperature 1.00; demais valores iguais) e integra a identidade do cache. O seletor fica disponível para Pure C e Qwen Python local; Native Q4 não oferece o seletor.
- **Motivo:** permitir comparação A/B com mesmo texto e referência, sem alterar silenciosamente as gerações existentes.
- **Limites:** “Naturalidade experimental” descreve uma configuração, não uma melhora garantida. A escolha amostrada pode alterar pronúncia e consistência; requer escuta comparativa. O serviço não declara qualidade perceptual a partir de testes funcionais.
- **Evidência:** `services/voice_intelligence/sampling.py`, `services/qwen3_purec_tts.py`, `services/qwen3_tts_worker.py`, `services/narration_service.py`, `ui/narration_panel.py` e testes do perfil de amostragem.

## ADR-007 — Redução opcional de fundo agudo estacionário

- **Estado:** Integrada como opção manual e desligada por padrão; validação perceptiva com voz real permanece pendente.
- **Decisão:** O modo `moderado`/`forte` analisa a narração concluída uma vez, exige evidência de fundo agudo estacionário nas pausas e grava um WAV novo. A origem e os manifestos existentes são preservados; quando a evidência é insuficiente, a saída permanece sem alteração.
- **Compatibilidade:** Disponível apenas para Pure C. É mutuamente exclusiva com o Auto Studio BVI 3.2/3.3 para não empilhar dois redutores de ruído. A seleção e a versão do filtro fazem parte das assinaturas de cache/manifestações multivozes.
- **Limites:** O algoritmo não é um removedor universal, não separa com garantia sibilância de ruído e não prova redução durante a fala. A decisão é heurística; escuta do resíduo e comparação da mesma tomada continuam necessárias.
- **Evidência:** `services/voice_intelligence/hiss.py`, `services/narration_service.py`, `services/multivoice_narration.py`, `ui/narration_panel.py`, `ui/multivoice_panel.py`, `scripts/tratar_chiado.py` e `tests/test_narration_hiss.py`.

## ADR-008 — Recuperação local e atualização segura da timeline

A timeline aplica edições vindas da cena quando o evento de mouse do Qt já
terminou. Antes de recriar a cena, a interface descarta referências à cena
anterior e encerra gestos em andamento. Após dividir, seleciona a parte à
direita. Os instantâneos do histórico podem compartilhar listas imutáveis de
transcrição enquanto guardados. Desfazer e refazer materializam cópias editáveis.

A recuperação guarda um JSON por projeto ou rascunho em `%LOCALAPPDATA%/BFS/recovery`.
O editor agenda a gravação fora da thread da interface após as edições e
verifica alterações periodicamente. Uma gravação atômica substitui a cópia
anterior. Ao abrir o programa, a cópia mais recente pode ser recuperada.
O menu **Projeto → Recuperações de projeto** permite abrir ou excluir cada
cópia. Se o projeto original tiver sido substituído ou alterado fora da sessão,
a recuperação abre como rascunho. Projetos antigos ainda podem oferecer o
arquivo lateral `.autosave` na abertura do original.

**Fechar lacunas** permite escolher uma camada. Clipes vinculados e legendas
ancoradas acompanham o deslocamento. Outras camadas mantêm sua posição.
Camadas bloqueadas e colisões de acompanhantes impedem a operação.

A validação Windows processou 24 divisões pela lâmina com MP4 de teste e
reabriu a cópia com 25 clipes. Um teste em processo isolado encerrou o editor
de forma abrupta depois de confirmar a gravação e recuperou o corte de um
rascunho sem caminho. O relatório local `%LOCALAPPDATA%/BFS/logs/studio-crash.log`
registra falhas que o runtime Python consegue capturar.

## ADR-009 — Máscara do Chroma Key e acompanhamento de tela

Prévia e exportação multiplicam a máscara de cor pela transparência
de origem antes de aplicar opacidade, fades e escala. O Chroma Key usa
crominância com amostragem 4:4:4, e cores neutras são tratadas em RGB.
O conta-gotas amostra o clipe isolado antes dos ajustes de cor. A máscara
é calculada sobre a mesma entrada, enquanto os ajustes de cor e a
redução de reflexo atuam no primeiro plano. Para verdes e azuis a
compensação de sombras usa uma tabela Cb/Cr no filtro nativo
[`lut2`](https://ffmpeg.org/ffmpeg-filters.html#lut2_002c-tlut2). A direção
da crominância determina o recorte e um piso preserva cores neutras.
O usuário pode voltar à distância da cor escolhida desativando a opção.
**Ver transparência** usa um fundo quadriculado apenas no quadro de
inspeção.

**Delimitar área do Chroma Key** guarda um retângulo na referência
normalizada da mídia, antes de crop, rotação ou escala. Na opção de
contorno, o grafo calcula bordas RGB em uma cópia limitada a 960×720,
aplica o nível escolhido e preenche o fundo a partir da borda do
retângulo. Contornos fechados viram uma máscara de primeiro plano e a
suavidade ajusta a transição. **Cor + contorno** protege esses interiores
mesmo se tiverem a cor amostrada. A máscara volta às dimensões originais
e a cor do assunto vem da própria mídia. O mesmo grafo roda na prévia e
na exportação. Para contornos com interrupções ou fundo texturizado,
ajuste o nível de bordas ou use **Só cor**.

O preenchimento vinculado ao clipe usa a mesma máscara na prévia e na
exportação. O grafo enquadra a mídia de preenchimento no quadro do clipe,
compõe o primeiro plano sobre ela e preserva a transparência anterior à
chave. A referência fica no projeto. Vídeos de preenchimento repetem sem
áudio, e sua posição temporal segue a mídia original após cortes.
Na prévia, o clipe com preenchimento usa o original para preservar a
crominância e o alfa que o proxy H.264 pode perder.

Para usar um bloco editado da timeline, selecione dois blocos sobrepostos
e use **CK**. O clipe com chave ativa recebe o preenchimento. Se ambos ou
nenhum estiverem com a chave ativa, recebe o que estiver à frente.
O projeto guarda o ID do bloco de preenchimento e o instante de entrada
na origem do clipe com chave. Prévia e exportação leem o trecho aparado,
a velocidade, a escala e a posição do bloco vinculado. Ele só aparece
através da máscara, durante seu trecho útil. A mixagem de áudio da
timeline segue as configurações das próprias faixas.

As alças da prévia mantêm a proporção e usam o canto oposto como apoio.
O editor aplica posição e escala juntos em uma operação reversível.

Para inserir um vídeo atrás da área recortada, coloque-o na faixa
inferior e use **Rastrear movimento em outra camada** no clipe de cima.
O operador define uma região de busca incluindo o deslocamento da tela.
O worker amostra a cor a 12 quadros por segundo e gera keyframes de
posição e escala no clipe inferior, dentro do intervalo compartilhado.
Essa análise local precisa que a região colorida esteja visível.
Ajuste de perspectiva em quatro cantos e rastreamento após oclusões
prolongadas não fazem parte deste modo.
