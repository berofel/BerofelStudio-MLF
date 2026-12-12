# BCE 2.1 e Diretor por Voz

## Limpeza automática na timeline

**Aplicar edição** roda só os módulos marcados e aplica o resultado direto
à timeline. Um Ctrl+Z restaura o lote. O botão autoriza as sugestões que
pediriam revisão individual e preserva bloqueios, proteções obrigatórias,
alcance In/Out e vínculos de áudio e vídeo. A prévia explícita por
duração-alvo e as ações avulsas continuam com seus próprios fluxos.

Para comparar os dois conjuntos de módulos em cópias em memória, com
cache frio e quente, use o Python do editor.

```powershell
python scripts/medir_bce_projeto.py projeto.berofel.json --limpeza-direta --relatorio limpeza.json
```

Use `--in-out ENTRADA SAÍDA` para reproduzir o alcance, `--time-lapse`
quando o teste original usava a opção e `--referencia` para registrar a
duração de um projeto editado anteriormente. O relatório contém fases
de extração, VAD, ASR, contexto, verificação visual e aplicação, além
das propostas por módulo e dos clipes que determinam o fim da sequência.
A atualização da interface é medida separadamente no editor.

No ensaio Windows com vídeo sintético de 32 s, Silero e Parakeet locais
e nenhum comando do Diretor, as duas configurações removeram 22,088 s
em quatro cortes e terminaram em 9,912 s. Só havia propostas de silêncio
nesse material. Silêncios levaram 0,836 s a frio e 0,006 s com cache.
O lote completo levou 7,921 s a frio e 0,020 s com cache. No lote frio,
extração somou 0,202 s, VAD 0,612 s, Parakeet 6,834 s, regras
contextuais 0,006 s e análise visual 0,258 s. Cada montagem em memória
levou menos de 0,5 ms. Os hashes da mídia e do projeto foram preservados.
O ensaio não usa o projeto histórico de 50 min.

No painel Qt executado no Windows, o worker real aplicou os mesmos
quatro cortes, dispensou a janela de revisão e atualizou a interface
em 14,2 ms. O projeto reabriu com 9,912 s e exportou um MP4 de 9,92 s
com áudio e vídeo. Um Ctrl+Z voltou a 32 s. A regressão sintética do
PR #3 foi repetida no checkout Windows de base `0c7f00a`: 900 propostas
sobrepostas se tornaram 300 cortes em uma transação, de 50 para 20 min.
Undo restaurou 50 min e Redo voltou a 20 min. Outro teste rejeitou o
resultado quando a timeline mudou antes de o worker entregar o lote.
O adaptador local reaproveita a subtração de acelerações do commit
publicado `8c6e733` e mantém as proteções do BCE e do Diretor.

## Contexto e Diretor

Abra o editor pelo atalho habitual. Em **Assistente IA**, use **Contexto**
para analisar o escopo atual. A ação **Prévia por duração-alvo** usa o
relógio da sequência, mesmo em clipes recortados ou acelerados. Falas
sujeitas a revisão só entram no cálculo após aceite individual. A prévia
mostra o tempo estimado e os cortes propostos antes de modificar a timeline.
Sobreposições, marcadores, transições, vínculos e faixas bloqueadas podem
restringir os cortes e impedir que o alvo seja atingido.
Uma janela de silêncio com mudança de cena pode ser dividida em partes
revisáveis. Regiões sem cobertura visual permanecem no projeto.
As falas do resumo usam frames completos e só podem avançar sobre uma
borda quando a expansão respeita as falas vizinhas e as proteções.
A prévia usa **Remover silêncios**, **Vícios de linguagem** e **Time Lapse**
conforme os controles do painel. Cada ação entra uma vez na estimativa;
as operações selecionadas são aplicadas em um Undo. Desmarque **Usar
LSA na relevância das falas** para comparar a prévia com os sinais
lexicais e contextuais. As janelas visuais de blocos que apontam para
o mesmo arquivo são agrupadas antes de chamar o scanner.

Uma revisão do BCE ou do Diretor expira quando mudam o formato do quadro,
a cobertura da transcrição ou a política de Time Lapse do projeto.
Reanalise para obter sugestões válidas. Uma aprovação de revisão antiga
é recusada antes que a timeline ou o registro de ocorrências sejam alterados.

Na lista de sugestões, **Ver evidências** abre os indícios usados pelo
BCE, incluindo referências a outras falas, leituras heurísticas de
intenção e humor, entidades e justificativas visuais, quando disponíveis.
O cartão mostra a posição do trecho na timeline. Os tempos citados nas
evidências usam o relógio da gravação para localizar a fala original.

Em **Diretor**, crie um preset, cadastre a frase ou importe uma amostra
para obter um rascunho com Parakeet. Salve apenas depois de conferir o texto.
Selecione a gravação para detectar os comandos. Para uso manual, aplique o
preset à seleção ou arraste o botão do preset para a timeline. Marque cada
ação que pretende aplicar. Nas ações de tempo, defina a posição relativa
ao início do trecho e, para remoções, escolha se a lacuna deve permanecer
ou ser fechada nas faixas sincronizadas. Edições que conflitam são recusadas
antes de alterar o projeto. A legenda e as sobreposições são mapeadas para
o resultado. A confirmação pode aplicar várias ocorrências revisadas em um
só Undo. Para efeitos, legendas, áudio e transições, uma faixa de destino
pode ser escolhida por nome para reutilização entre projetos.

Na detecção, um comando com prefixo explícito pode aparecer dentro de uma
fala maior, desde que haja limites reconhecíveis entre as palavras. A
frase válida mais longa tem prioridade. Gatilhos aproximados aparecem
como incertos, com o texto ouvido na revisão. Um término aproximado do
Time Lapse entra como alternativa ao limite confirmado. Na busca
retrospectiva, o Diretor reaproveita as falas em cache nas partes
contíguas da mesma gravação e combina esse contexto com indícios visuais.

**Cena atual** propõe o intervalo entre mudanças de plano detectadas pelo
FFmpeg. Quando falta uma mudança em uma das bordas, a prévia informa que
usou o limite da janela analisada. **Junção existente** lista pares
editáveis com margem de mídia e mostra a duração disponível. Escolha o
par no diálogo de revisão. Essa opção preserva a duração da sequência
usando a margem de um dos lados. Ela aceita transição, marcador, mídia
ou texto independente.

Em **Ocorrências do projeto**, abra a prévia, retome ações pendentes ou
restaure um descarte para revisão. A restauração não aplica os efeitos.
Em uma ocorrência já aplicada, ajuste a proteção por tempo ou pela
posição atual dos efeitos. Os objetos continuam associados à ocorrência
depois de desagrupar. As ações pendentes de uma ocorrência já aplicada
usam o intervalo já aprovado.

Para registrar um gatilho, use **Gravar frase de exemplo**. O editor
oferece escolha quando há mais de uma entrada e aceita o formato nativo
do microfone quando a entrada não suporta mono a 48 kHz. A captura
temporária vai somente ao Parakeet local e abre como rascunho editável.

Na ação **Música**, o volume sob a fala pode ser definido ao escolher o
arquivo. O editor usa os tempos de palavras da gravação e cria uma curva
de volume editável. Em **Legenda**, um texto em branco gera legendas a
partir dos timestamps locais. **Estilo de legenda** usa a lista de presets
do editor. **Silenciar fala do comando** tem confirmação própria e usa
um multiplicador de ganho no intervalo reconhecido. A opção fica
indisponível quando a fala não corresponde a um gatilho isolado.

O armazenamento de presets usa o perfil local do aplicativo. Mídias importadas
são copiadas por conteúdo. Ocorrências são persistidas dentro do projeto.
Os núcleos BCE e Diretor rodam offline, com Parakeet e Silero pelos caminhos
existentes do editor. A verificação visual usa o FFmpeg empacotado.

Validação desta etapa no Windows:

- 112 testes do ZIP com o FFmpeg no PATH.
- Suíte do editor: 1.032 testes, com 1.025 aprovados e 7 ignorados.
  O seletor final de LSA também foi verificado no ensaio Qt e nos testes
  focados do planejador de duração.
- A revisão Qt de duas ocorrências aplicou remoção com fechamento de
  lacuna, aceleração a 4×, dissolvência, legenda e marcadores. O projeto
  passou de 12 s para 7 s com áudio e vídeo sincronizados, fez Undo/Redo
  de todo o lote em uma operação, reabriu e exportou um MP4 de 7 s.
- Benchmarks sintéticos do ZIP: 1.000 decisões BCE em 0,178–0,193 s,
  planejamento de duração em 0,538 s e 50 ocorrências em 0,012 s.
- Smoke Qt com mídia gerada localmente: aplicação seletiva de legenda por
  preset, corte não marcado preservado, render da prévia, MP4 com áudio e Undo.
- Legenda vertical com revelação por palavra: comparação entre os quadros
  da prévia e do MP4 e verificação de acentos e sequências de emoji.
- Projeto sintético com áudio e vídeo vinculados e título em outra faixa:
  duração reduzida de 7 s para 5 s, título deslocado de 6 s para 4 s, MP4
  de 5 s com áudio e vídeo e Undo/Redo entre as duas durações.
- Os quatro casos da auditoria BCE foram reproduzidos com a análise
  integrada e o executor da timeline. A repetição só foi cortada após
  aceite individual. O exemplo acessório saiu sem afetar sua explicação.
  A fala lateral saiu sem separar pergunta e resposta. No caso visual,
  o FFmpeg detectou a mudança de cena na gravação de teste de 32 s.
  A prévia Qt mostrou um piso protegido de 3,68 s e estimou 5,08 s
  para um alvo de 8 s. O MP4 exportado durou 5,08 s, com áudio e
  vídeo, e o hash da fonte permaneceu igual. Nesse ensaio, a fala
  temporizada e a pausa foram fornecidas como dados de teste.
- Um arquivo sintético de 50 min verificou o acesso visual perto do
  fim de uma fonte longa. A proposta analisou apenas a janela entre
  49:46 e 49:58, mais a margem do scanner. O FFmpeg localizou a
  mudança em 49:52, e o BCE preservou seu entorno mesmo com ponto
  de entrada em 49:45. A repetição retornou a mesma análise pelo cache
  sem chamar novamente o scanner. O teste cobre busca e proteção visual.
- Um cancelamento disparado depois de iniciar o FFmpeg encerrou o
  processo e removeu o diretório temporário da análise visual. O hash
  da fonte e a revisão do projeto permaneceram iguais. A primeira
  tentativa seguinte executou a leitura novamente e a segunda
  reutilizou somente o resultado completo.
- No Qt, uma sequência de 18 s combinou 2 s de corte de silêncio,
  2 s poupados em Time Lapse a 2× e 0,40 s de hesitação. A estimativa e
  o MP4 exportado coincidiram em 13,60 s. Áudio e vídeo vinculados
  permaneceram sincronizados, e um Undo reverteu o conjunto. O teste
  forneceu a transcrição e o VAD como dados sintéticos e executou a
  verificação visual e a exportação com FFmpeg. O detector manteve a
  palavra “chave”, que antes podia ser classificada como hesitação.
- Transcrição real offline pelo Parakeet em amostra eSpeak PT-BR de teste
  com 7,75 s. O fluxo do editor retornou 11 palavras temporizadas. Um
  gatilho reconhecido entre 0,268 s e 3,300 s criou um marcador nativo
  no frame correspondente a 0,28 s, após confirmação.
- Um preset manual acelerou a 4× o intervalo original de 2 s a 6 s e
  inseriu um título no intervalo resultante de 2 s a 3 s. O projeto
  reabriu com a proteção, e a prévia e a exportação FFmpeg funcionaram.
  O MP4 de 7 s continha áudio e vídeo.
- Testes do editor cobrem reconciliação de ocorrências após dividir a
  origem, descarte persistente e reposicionamento de efeitos com ajuste
  manual preservado após um corte anterior.
- No Qt, um efeito desagrupado foi movido e a proteção foi atualizada
  para 6–8 s pela lista de ocorrências. Um descarte voltou para revisão,
  sem aplicar ações, e o projeto reabriu com uma única cópia do efeito.
  Undo/Redo, prévia e exportação de MP4 com áudio e vídeo foram conferidos.
- O Windows informou uma entrada estéreo Float a 44,1 kHz, que também
  aceita o formato mono a 48 kHz. Um áudio de
  teste nesse formato passou pela conversão para WAV PCM16 e pela
  transcrição no Parakeet real. O ensaio não ativou o microfone físico.
- Uma amostra eSpeak de 7,75 s também passou pela pipeline completa do
  Parakeet, pelo reconhecimento do Diretor e pela exportação de áudio.
  Com dois gatilhos prefixados concorrentes, foi escolhido o mais longo.
  A alternativa aproximada permaneceu em revisão e somente o comando
  aprovado pela interface Qt criou um marcador a 0,28 s. O arquivo de áudio
  exportado manteve 7,75 s.
- Em mídia sintética, o modo **Cena atual** partiu de 5,3 s e sugeriu
  3,05–7,05 s. A legenda foi aplicada pelo diálogo Qt e exportada em MP4.
  No modo **Junção existente**, o diálogo mostrou duas opções, em 2 s
  e 6 s. A dissolvência foi aplicada apenas em 6 s e o MP4 manteve 8 s,
  com áudio e vídeo e Undo/Redo. A comparação de quadros e de áudio
  também verificou que buscar no meio do fade preserva a fase do efeito.
- Um preset de imagem e som foi reaplicado pela revisão Qt após a
  mudança de nome dos arquivos originais. O projeto foi reaberto e
  preservou posição relativa, fades e keyframes. A prévia, um MP4 com
  áudio e vídeo de 3 s e o Undo/Redo foram verificados.
- O caso **Diamante** foi reproduzido com palavras temporizadas
  fornecidas pelo teste. A invocação pelo comando e a aplicação manual
  no mesmo intervalo criaram sobreposição e som com parâmetros iguais.
  Depois de reabrir, o quadro da prévia e o do MP4 mostraram a
  sobreposição, e o áudio decodificado do MP4 confirmou o som no
  intervalo previsto. O ensaio executou FFmpeg e usou mídia sintética.
- No ensaio de prioridade do Diretor, um Time Lapse autorizado a 4×
  manteve o trecho original de 2 a 6 s apesar de uma indicação de
  silêncio do módulo automático. A proteção persistiu ao reabrir.
  A sequência caiu de 10 para 7 s e o sinal que marca a volta da fala
  apareceu após 3 s na prévia e no MP4. A fala e o VAD foram simulados
  pelos dados de teste, com renderização e análise de amostras reais
  do FFmpeg.
- Em testes com áudio gerado localmente, o FFmpeg aplicou redução de
  música a 25% do volume durante a fala simulada. A máscara da fala do
  comando foi verificada após reabrir e em uma janela da prévia. A curva
  de volume do clipe permaneceu intacta. Um comando sobreposto a diálogo
  foi recusado antes de aplicar qualquer ação.

O aceite editorial com as gravações de 1h20 e 50 min e o corte de referência
depende do acesso a esses materiais. A captura pelo microfone e a
calibração auditiva dos efeitos ainda precisam de uma sessão real. O
executor recusa aplicar uma âncora que ficou descontínua ou perdeu os
frames de origem necessários. Uma edição que deslocaria uma transição
preexistente também é recusada. As transições solicitadas no lote são
inseridas após as edições de duração.

## Medição local em projetos

Use o mesmo Python do editor. A medição produz prévias com e sem LSA,
registra tempos, cache e economia por módulo no relógio da sequência.
O arquivo do projeto e a mídia permanecem como entradas. O relatório
exclui texto, nomes de clipes e caminhos privados.

```powershell
python scripts/medir_bce_projeto.py projeto.berofel.json --alvo 1200 --relatorio novo-relatorio.json --repetir
```

Em uma sequência sintética de 26,27 s, com fala eSpeak repetida e uma
pausa inserida, Silero e Parakeet rodaram no runtime local. A análise
levou 6,287 s na primeira execução e 0,021 s com cache, mantendo as
mesmas sugestões. A prévia chegou a 17,87 s para um alvo de 16 s.
O LSA obteve três componentes e produziu os mesmos intervalos da versão
sem LSA nessa amostra. A estimativa manteve as falas que exigiam aceite.

Acrescente `--referencia corte.berofel.json` para comparar com um projeto
que aponta para as mesmas fontes. A comparação mapeia o material retido ao
relógio original, conta intervalos sobrepostos uma vez e mede a
concordância temporal das remoções. Time Lapse fica fora dessa métrica.
Se a mídia foi reutilizada e a referência perdeu a identidade do clipe,
o script sinaliza a ambiguidade. Um MP4 exportado não contém esse
mapeamento e, sozinho, não serve de entrada para essa comparação.

No ensaio local com Silero e Parakeet, o script identificou a remoção
de 4–7 s da referência sintética. A prévia sugeriu 0,48 s em outro
intervalo, com sobreposição zero. Os hashes dos dois projetos e da
fonte permaneceram iguais.

O relatório registra também `sampled_process_tree_peak_rss_mib` quando
há psutil. É a maior soma amostrada da memória residente do processo e
dos filhos visíveis, a cada 100 ms. Picos mais curtos podem ficar fora
da amostra e páginas compartilhadas podem ser contadas mais de uma vez.
Uma execução com 11,135 s de fala eSpeak no Windows registrou 822,03 MiB
ao longo de duas rodadas, com 7,282 s na primeira análise e 0,016 s com cache.
Os hashes do projeto e do WAV permaneceram iguais e o relatório omitiu
os caminhos da pasta de teste.

O planejamento local de duração-alvo foi medido com um clipe sintético
a 25 fps e pausas elegíveis de 0,8 s espaçadas por 2 s. A mediana de três
execuções com 250, 1.000 e 4.000 intervalos passou, respectivamente, de
17,8 para 4,8 ms, de 228,2 para 18,8 ms e de 3.411,2 para 81,4 ms.
A busca pelo fim dos cortes encontra apenas as interseções relevantes e
mantém a ordem de revisão. As duas versões produziram as mesmas contagens
de operações (225, 900 e 3.600) e durações estimadas (322, 1.282 e
5.122 s). Em 120 cenários sintéticos com intervalos sobrepostos e
sequências a 25, 30 e 60 fps, a comparação com a busca anterior também
confirmou igualdade das operações e do resumo. A medição cobre somente
o planejamento com dados em memória.

Na aplicação dos cortes, o reajuste da timeline localiza as legendas por
âncora. Com dois clipes sintéticos, um corte no primeiro e 4.000 no
segundo, a mediana de três execuções da montagem em memória passou de
676 ms para 81 ms. Ambas resultaram em 4.003 clipes e 4.810 s. Um teste
separado verificou que uma legenda do segundo clipe, dividido e deslocado
pelo corte anterior, conservou o texto, a duração e o vínculo com o
fragmento correto. A medição exclui interface, render e exportação.
