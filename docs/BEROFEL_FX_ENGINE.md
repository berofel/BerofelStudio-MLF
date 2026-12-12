# Berofel FX Engine 1.0

A biblioteca **FX** fica à esquerda. Selecione um clipe compatível e clique em **Aplicar**, ou arraste um efeito até o clipe. Abra a aba **FX** à direita para editar a pilha. Uma aplicação em lote, uma mudança na pilha ou uma ferramenta de tempo corresponde a uma entrada no histórico. **Prévia** na biblioteca renderiza uma pequena amostra visual sintética sob demanda. Áudio é conferido pelo player manual da timeline.

## Catálogo e controles

| Área | Implementação |
|---|---|
| Transições | 54 variantes nativas de `xfade` mais corte seco. Solte na junção. Arraste a ponta direita da faixa laranja para redimensionar. Dois cliques abrem a duração. Para substituir, selecione os dois clipes e aplique outra transição. Para remover, selecione o clipe que começa na junção e use a aba FX. |
| Vídeo | 36 presets de aparência, geometria e máscaras. Intensidade 0–100. Supõe prévia SDR. O Chroma Key existente continua disponível em Propriedades. |
| Animação | 27 presets de entrada, saída, loop e duração inteira. Intensidade e janela de entrada/saída ou período. Movimentos relativos ao canvas e curvas determinísticas. Os keyframes de transformação existentes continuam disponíveis. |
| Cor | 20 colorizações próprias e LUT 3D local. Intensidade 0–100 e pontos de intensidade por segundo. Na LUT, use `.cube` RGB de 2–64 pontos por eixo, até 8 MiB. |
| Áudio | 18 presets na pilha, crossfade de potência aproximadamente constante na sobreposição existente, J-Cut e L-Cut para áudio separado e desvinculado com margem de fonte. Frequência configurável nos filtros de frequência. Preserve a folga de pico ao combinar trilhas. |
| Sons | Whoosh, impacto e riser procedurais. Duração de 0,08–8 s, intensidade e tonalidade de 35–1600 Hz. Escolha um WAV novo para adicionar à faixa ativa. O arquivo é um ativo do projeto, como qualquer outra mídia importada. |
| Tempo | Congelar imagem no cursor, reversão em janelas, 0,5×, timelapse 2×/4× e rampa com 2–12 etapas. |
| AutoFX | Podcast, Shorts e Reels, Cinematográfico, Tutorial e Gameplay. Ativação manual, intensidade, intervalo mínimo, duração mínima/máxima e tipos permitidos. |

A transição nativa mantém os tempos e os trims já escolhidos. Ela usa o último quadro sobrevivente da composição de saída e os quadros em movimento da entrada. O áudio e as legendas preservam sua posição. É deliberadamente uma transição com quadro de saída fixo. As transições antigas continuam disponíveis na biblioteca **Transições**. Em um encaixe curto, o efeito é limitado à duração da entrada e exige pelo menos dois quadros. Ao mover o clipe para longe da junção, a ligação deixa de renderizar.

O congelamento mantém áudio e duração. Escolha novamente o item para remover. A reversão atua na mídia e no áudio vinculado que estiver editável. Clipes reversos ficam fora do escopo de ferramentas de fala e cortes automáticos. O editor bloqueia a reversão de um clipe com transcrição ou legenda ancorada. A rampa gera clipes de velocidade constante em etapas, aproxima uma curva linear, suave, ease-in ou ease-out e pode mudar a duração. Os clipes posteriores mantêm as posições. O editor confere sobreposição, limites de edição e palavras nas legendas vinculadas antes de aceitar uma rampa. O J-Cut/L-Cut exibe a direção da mudança e usa margem disponível apenas após a confirmação.

## Integração

O catálogo imutável de `berofel/core/fx.py` descreve IDs, versões, operações, limites e filtros. `Clip.fx` serializa a pilha em campos opcionais do projeto. Cada entrada tem UUID, ID/versionamento do preset, parâmetros, estado, pontos opcionais e âncoras de tempo de fonte. A cópia, a divisão e o recorte usam a origem da curva. O Undo, o Redo e a recuperação usam os snapshots já adotados pelo editor.

`berofel/services/fx_render.py` compila somente operações registradas. Aparência e áudio aplicam os filtros em ordem; animações geométricas compõem o transform do compositor canônico. Duas operações adjacentes de aparência que não precisam mudar a transparência compartilham a extração de alfa. As curvas de cor são interpoladas no tempo, incluindo após seek. Os controles gerais de volume, posição, escala, rotação e opacidade permanecem no painel de propriedades.

`export_multitrack._graph_and_inputs` continua sendo a única origem do grafo para tocar, ver um quadro, preparar a prévia MP4 e exportar. O FFmpeg detecta filtros e variantes na build instalada. As transições normalizam FPS, timebase, formato e resolução. O preroll é local à janela e conserva o quadro de saída e um histórico curto dos efeitos sonoros com memória. O modo de prévia de 360p/540p/720p equivalentes reutiliza a política do editor e pode reduzir a resolução dos efeitos antes da composição. O export usa o tamanho do projeto.

Proxies, escopo das janelas e exportação em partes são os originais. Quadros estáticos com FX e miniaturas animadas sob demanda usam um cache local LRU em `BFS/timeline/fx`. A chave inclui assinatura da fonte e LUT, temporização, canvas, efeitos, parâmetros, curvas, composição e identidade do FFmpeg. `BFS_FX_CACHE_MB` define o tamanho em MiB. Zero desativa novas gravações. O cache guarda somente arquivos PNG ou GIF sob nomes hash; a exportação sempre recompõe a mídia. A prévia contínua mantém as janelas normais do editor.

O caminho padrão é CPU. **Vulkan experimental** usa inversão horizontal/vertical somente se o binário e a GPU produzirem a mesma saída RGBA na sonda. Operações consecutivas compartilham o upload e o download. Se o caminho falhar, a prévia retoma em CPU e o render pode repetir em CPU. A preferência é da sessão. O programa não precisa de CUDA, novos modelos, plugins ou acesso à rede.

O AutoFX não executa ASR, VAD ou síntese. Lê palavras Parakeet já salvas, sinais de pico na waveform já cacheada e candidatos do Clipador disponíveis na sessão. Concentra as intervenções em palavras e eventos com evidência. Um pico de waveform é um proxy acústico e não equivale a RMS nem constitui prova de ênfase. As sugestões só são aplicadas ao confirmar o comando, em um único Undo.

## Criar um preset

1. Escolha um ID novo e permanente em `berofel/core/fx.py`. Guarde a versão inicial e descreva categoria, efeito, dependências e custo.
2. Reuse uma operação existente ou adicione um compilador com argumentos fixos em `fx_render.py`. O projeto só pode fornecer números validados e referências locais autorizadas.
3. Para aparência, teste primeiro uma imagem com alfa e uma segunda trilha. Para movimento, compare um seek e um frame exportado no mesmo tempo.
4. Rode o teste de catálogo no FFmpeg usado pelo editor. Use também um vídeo sem áudio, projetos antigos e um destino de exportação que não seja a mídia original. Não mude o significado de um ID antigo.

A arquitetura usa as convenções de parâmetros e disponibilidade do [FFmpeg](https://ffmpeg.org/ffmpeg-filters.html), incluindo [xfade](https://github.com/FFmpeg/FFmpeg/blob/master/libavfilter/vf_xfade.c), e a organização por pilha e janela encontrada em [Shotcut](https://shotcut.org/features/) e [Kdenlive](https://docs.kdenlive.org/en/tips_and_tricks/tips_and_tricks/timeline_preview_rendering.html). As referências de composição e transições de [MLT](https://www.mltframework.org/plugins/PluginsTransitions/), efeitos [Frei0r](https://frei0r.dyne.org/), shaders [GL Transitions](https://github.com/gl-transitions/gl-transitions), [OpenShot](https://github.com/OpenShot/libopenshot), animação [Glaxnimate](https://gitlab.com/mattbas/glaxnimate), cor [OpenColorIO](https://github.com/AcademySoftwareFoundation/OpenColorIO) e [libplacebo](https://code.videolan.org/videolan/libplacebo) orientaram a avaliação de alternativas. Premiere e CapCut serviram como referências de funcionalidade. Nenhum código de filtro ou shader desses projetos foi incorporado. Veja [avisos de terceiros](THIRD_PARTY_NOTICES.md).

## Verificar

Com o venv do editor ativo, em Windows:

```powershell
python -m unittest discover -s tests -p test_fx_engine.py -v
python -m unittest discover -s tests -q
python -m compileall -q berofel
python scripts/benchmark_fx_engine.py --output "$env:TEMP\berofel-fx-perf.json"
python main.py
```

A build comercial, suporte HDR, mapas contínuos de velocidade, interpolação óptica, parâmetros animáveis além das propriedades já expostas, ducking entre faixas, cache de vídeo renderizado das janelas e a biblioteca expandida de 60 efeitos GPU exigem etapas próprias. Os cinco estilos AutoFX são heurísticas iniciais e ainda não incorporam toda a lógica editorial de mudança de tópico, métricas Silero persistentes, máscaras de ganho ou detecção semântica independente. A avaliação de desempenho em máquina física com 4 GB continua pendente. [Relatório de medição](RELATORIOS/BEROFEL_FX_ENGINE_PERFORMANCE.md).
