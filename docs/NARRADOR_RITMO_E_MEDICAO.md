# Ritmo e velocidade do narrador

Na aba **Várias vozes**, escolha o mesmo perfil e o mesmo motor que já usava. Para um primeiro teste de ritmo, selecione **Leitura contínua** e **Amostragem padrão do Qwen**. Uma pausa configurada de 200 ms passa a contar o silêncio que cada personagem já deixou na gravação.

## O que chega ao sintetizador

| Controle | Efeito na geração |
| --- | --- |
| Leitura contínua | Mantém o turno da mesma personagem em uma chamada quando cabe no limite configurado do Pure C, 1.200 caracteres. Respeita a direção por parágrafos quando aprovada. Em uma oração longa demais, prefere uma fronteira próxima do limite com vírgula, ponto e vírgula ou início de outra oração. Em português, penaliza quebras como “com a / lanterna”. |
| Leitura contínua com guia de atuação | Em um executável compatível, envia ao Pure C o vetor da voz e o exemplo acústico com a transcrição conferida da janela. A guia aprovada do perfil tem prioridade. Na ausência de uma guia separada, usa a própria referência conferida do personagem. O editor verifica os perfis usados e a capacidade do executável. |
| Naturalidade experimental | Na base desta atualização, leva à fila multivozes a amostragem que já existia em Uma voz. No Pure C, troca a temperatura de 0,50 para 0,65. Os dois perfis usam top-k 50, top-p 1,00 e penalidade de repetição 1,05. O motor pode escolher sequências acústicas diferentes, inclusive para a mesma pontuação. A escuta decide se a variação favoreceu aquela voz. |

Cada personagem mantém seu perfil de identidade. O servidor recebe cada turno individualmente. A guia oferece um exemplo de interpretação e a leitura contínua oferece mais texto de um mesmo turno como contexto. Os parâmetros pré-treinados do modelo permanecem os da instalação. A fila registra modo e amostragem no roteiro e na chave de cache. Roteiros anteriores abrem com sua leitura padrão.

## Como as pausas são calculadas

Para uma meta de pausa de `P` segundos, a montagem adiciona `max(0, P − silêncio_final − silêncio_inicial)`. Se a primeira fala tem 120 ms de silêncio no fim e a próxima tem 80 ms no início, as duas já somam a meta de 200 ms. Se a meta for 350 ms, entram 150 ms novos. A medição determina quantos frames de silêncio acrescentar. Todas as amostras da fala são preservadas, incluindo respirações e consoantes finais.

O leitor analisa até 500 ms em cada borda de um WAV PCM16. Uma janela de 5 ms conta como silenciosa se todos os canais tiverem RMS de até −60 dBFS e pico de até cerca de −54 dBFS. Um pico breve interrompe a contagem. Para formatos que não permitem essa medida, o leitor credita zero silêncio. Nas emendas internas impostas pelo limite do motor, as metas iniciais são 0 ms entre palavras, 40 ms após vírgula, 60 ms após ponto e vírgula, dois-pontos ou travessão, 90 ms após fim de frase e 120 ms após reticências. São parâmetros desta implementação e podem ser avaliados por escuta em PT-BR.

A timeline aplica essas pausas ao inserir ou reordenar a cena. Ao regenerar um clipe existente, o editor respeita o deslocamento manual dos clipes seguintes. Uma pausa que o próprio locutor fez pode ser maior que a meta.

## Velocidade e integridade

A fila grava a fala curta diretamente no destino final quando o backend entrega um WAV temporário próprio e válido. Publica por troca atômica após verificar o último frame. Um resultado de cache ou uma fonte externa passa por cópia validada. Falas longas usam blocos de até 32.768 frames na montagem, e partes válidas podem ser retomadas depois de uma interrupção. A fila grava o progresso por fala concluída. O Pure C lê o primeiro bloco de rede disponível e só anuncia o primeiro PCM quando chega uma amostra completa.

Na interface, o RTF de síntese é o tempo de geração informado pelo backend dividido pelos segundos de áudio recém-gerados. O indicador exclui áudio de cache e silêncios acrescentados na montagem. A fila também mede a primeira fala completa e o tempo total. No ensaio de linha de comando, o primeiro PCM começa a contar no envio do pedido de síntese, depois de preparado o servidor.

## Medição no Windows

Abra o PowerShell na pasta do projeto. Use em `$voz` o nome ou ID de um perfil autorizado já salvo. Os comandos usam o ambiente do editor.

```powershell
$pyBfs = Join-Path $env:LOCALAPPDATA 'BFS\venv\Scripts\python.exe'
$voz = 'NOME DO PERFIL'
& $pyBfs scripts/medir_narrador_local.py cadencia --perfil $voz --motor equilibrado --comparar ritmo --escuta-manual
& $pyBfs scripts/medir_narrador_local.py cadencia --perfil $voz --motor equilibrado --comparar guia --escuta-manual
& $pyBfs scripts/medir_narrador_local.py desempenho --perfil $voz --texto curto --primeiro turbo
& $pyBfs scripts/medir_narrador_local.py desempenho --perfil $voz --texto medio --primeiro equilibrado
```

**Escuta.** O comando `cadencia` envia três falas pela mesma fila do painel, em ordem sorteada A/B. Por padrão os dois personagens usam o perfil especificado. `--segundo-perfil "NOME"` permite avaliar duas vozes. Em `ritmo`, compara leitura padrão e contínua. Em `guia`, compara a leitura contínua com e sem a referência do próprio perfil. Fixa amostragem, texto e motor e usa a mesma seed quando o executável a suporta. Feche a tomada no player antes de dar as notas. O programa elimina os arquivos temporários da primeira cena antes de sintetizar a segunda e revela os modos no JSON final. Sem `--escuta-manual`, gera as medições e deixa as notas vazias. O voto é sequencial e depende da memória auditiva. Para decidir um padrão, repita com outra voz e escute se a última palavra continua inteira.

**Velocidade.** O comando `desempenho` prepara o perfil, mede cada motor em seis threads com uma execução de processo frio e três seguintes com o processo aquecido. O sistema operacional conserva o cache de disco. O JSON inclui duração, primeiro PCM, tempo de carga, RTF do backend, RTF total, mediana e intervalo das execuções quentes. O pico de RAM depende do monitor de processos disponível. Um perfil em cache continua elegível, porque a medição exige que a fala seja sintetizada de novo. Use a mesma entrada antes e depois da integração para medir o ganho do patch. Para controlar a ordem entre motores, repita o mesmo texto invertendo `--primeiro`.

**Chiado.** Use o WAV bruto e o tratado originados da mesma síntese. Escolha em cada arquivo a mesma pausa acústica, longe de respirações e sons de “s” e “ch”. Se a montagem mudou o tempo, ajuste os dois intervalos. Exemplo para uma pausa hipotética entre 1,20 e 1,45 s em ambos os arquivos.

```powershell
& $pyBfs scripts/medir_narrador_local.py ruido --trecho .\bruto.wav 1.20 1.45 --trecho .\tratado.wav 1.20 1.45
```

O relatório traz RMS, pico, fração de amostras em plena escala e energia de 4 a 10 kHz até o limite permitido pela taxa de amostragem. O teste com um tom de 6 kHz mediu o aumento esperado de 6,02 dB ao dobrar a amplitude. Compare pausas com o ganho de voz equivalente. Se o nível de toda a fala também subiu, o aumento absoluto dos agudos pode vir desse ganho. O comando mede arquivos existentes. A captura da saída bruta e da etapa final BVI 3.3 ocorre na instalação que tem essa etapa.

## Referências de implementação

O frontend do CosyVoice agrupa sentenças segundo pontuação e limite de comprimento. No Berofel, a unidade é o turno da personagem e as preferências de quebra consideram o português. [Código do CosyVoice](https://github.com/QwenAudio/CosyVoice/blob/main/cosyvoice/utils/frontend_utils.py)

O Piper converte a pausa desejada em amostras na taxa do áudio. No Berofel, esse cálculo recebe somente o silêncio que falta na emenda. [Montagem no Piper](https://github.com/OHF-Voice/piper1-gpl/blob/main/src/piper/__main__.py)

A implementação oficial do Qwen distingue condicionamento por vetor de locutor e condicionamento com áudio e texto. O adaptador Pure C usa a capacidade de guia que o seu executável anuncia e mantém o servidor agrupado por perfil. [Qwen3-TTS](https://github.com/QwenLM/Qwen3-TTS/blob/main/qwen_tts/inference/qwen3_tts_model.py) · [API Pure C](https://github.com/gabriele-mastrapasqua/qwen3-tts/blob/main/docs/serving/api.md)
