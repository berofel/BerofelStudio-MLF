# Chiado na narração

**BerofelStudio · Estudo técnico e correção local · 27 de novembro de 2026**

O primeiro teste cabe em uma única tomada. Ouça o WAV direto, uma pausa e as palavras que contêm “s”, “ch” e “f”. Se o fundo continuar quando o personagem cala, dá para medir o ruído isoladamente. Se desaparecer na pausa, guarde o instante da palavra em que volta. Cada observação leva a um tratamento diferente.

## Onde o ruído aparece

| Observação | Teste que decide o próximo passo |
| --- | --- |
| O “ssss” fica na pausa e debaixo da voz. | Meça duas pausas com a mesma textura de fundo. Compare original, tratado e o som retirado, chamado resíduo. |
| Só algumas consoantes espirram ou assobiam. | Volte ao mesmo “s”, “ch” ou “z”. Escute a vogal anterior, a consoante e a pausa seguinte. Só a consoante áspera sugere sibilância. |
| A vogal tem areia, metal ou efeito de água. | Escute o WAV bruto do Qwen e a saída do BVI da mesma geração. Se já estiver no bruto, repita mudando só a referência ou só o motor. |
| Há um apito de altura fixa, um “bzzz” ou pequenos estalos. | Procure uma linha de frequência, suas harmônicas ou um impulso curto. Anote se o defeito coincide com uma emenda. |
| Só acontece no editor, no fone ou no MP4. | Abra o mesmo arquivo em outro player e outro dispositivo, com volume semelhante. Localize a primeira saída em que ele acontece. |

**Situação deste projeto.** O relatório da alpha.5 identifica Qwen3-TTS Base 0.6B, Pure C e BVI, e informa que não houve nova inferência acústica naquele check-up. Na base acessível, o botão de redução de ruído do clipe aciona um filtro FFmpeg com piso fixo na montagem. O medidor anterior lia uma pausa indicada. A atualização deste estudo acrescenta um tratamento por perfil de ruído ao WAV gerado e uma ferramenta para tomadas já gravadas. A origem do chiado dos seus personagens depende da medição no Windows.

## Como outras equipes tratam o problema

| Equipe e prática documentada | O que aproveitamos no Berofel |
| --- | --- |
| Adobe Audition captura o fundo num intervalo somente com ruído e permite ajustar a redução por frequência. Para o efeito Noise Reduction, a documentação pede pelo menos meio segundo. [Adobe Audition](https://helpx.adobe.com/audition/desktop/effects-reference/noise-reduction-restoration-effects.html) | O operador pode apontar uma pausa real. Também há seleção automática quando várias observações sustentam o mesmo fundo. Uma pausa de 0,5 a 1 s facilita o teste manual. |
| iZotope RX modela ruído contínuo, distingue componentes tonais e de banda larga e suaviza os ganhos para evitar sons metálicos. Possui processamento específico de sibilância. [Spectral De-noise](https://downloads.izotope.com/docs/rx6/34-spectral-de-noise/index.html) · [De-ess](https://downloads.izotope.com/docs/rx6/24-de-ess/index.html) | O redutor procura um fundo espalhado em frequência e restringe a atenuação. Uma linha estreita pede investigação própria. Uma fricativa forte ganha proteção. |
| Audacity oferece escuta do resíduo. Encontrar voz reconhecível no material removido indica perda de sinal desejado. [Manual do Audacity](https://manual.audacityteam.org/man/noise_reduction.html) | O comando de resíduo usa exatamente a mesma tomada e o mesmo ajuste. Ouça em particular as terminações “-s” e “-z”, a respiração e as consoantes fracas. |
| Focusrite investiga ganho e piso de ruído da interface. Shure descreve interferência, hum e cabeamento. Focusrite também separa falhas do sistema de reprodução no Windows. [Ganho](https://support.focusrite.com/hc/en-gb/articles/115005675925-Noise-at-high-gain-levels) · [Interferências](https://www.shure.com/en-GB/insights/whats-that-noise-and-how-to-fix-it) · [Reprodução no Windows](https://support.focusrite.com/hc/en-gb/articles/23199757297298-Troubleshooting-glitchy-audio-on-Windows) | Verifique a gravação original e escute o mesmo WAV fora do editor. Esse teste pode poupar todas as tentativas de alterar o sintetizador. |
| Microsoft descreve supressão de som de fundo em reuniões. O RNNoise, de Jean-Marc Valin, combina processamento de sinal e rede recorrente para ruído variável. [Microsoft Teams](https://support.microsoft.com/en-us/teams/troubleshooting/how-microsoft-teams-uses-ai-to-enhance-audio-and-video-in-meetings) · [Trabalho original sobre RNNoise](https://jmvalin.ca/papers/rnnoise_mmsp2018.pdf) | Para ventilador oscilante, trânsito ou outras vozes sobrepostas, vale comparar outra tomada com um restaurador dedicado. Em clonagem, respiração, ataque e timbre também fazem parte da referência. O tratamento entregue roda offline com NumPy. |

## Causas na gravação, no perfil e no Qwen

| Indício e hipótese | Como confirmar e corrigir |
| --- | --- |
| Fundo difuso constante na gravação. Distância do microfone, sala, ar-condicionado, ruído próprio ou pré-amplificador. | Escute uma pausa na gravação original e na janela selecionada. Se possível, aproxime a voz do microfone, ajuste o ganho com folga para picos e reduza a fonte ambiental. Se a gravação for única, trate uma cópia com uma pausa representativa. |
| Ronco em 50/60 Hz com harmônicas, zumbido de USB, interferência ou apito fixo. | Veja se há picos estreitos nas pausas e se mudam ao trocar uma conexão. No trecho gravado, avalie um filtro estreito na frequência medida e apenas nas harmônicas audíveis. Um pico a 60 Hz sozinho não identifica o aparelho de origem. |
| Arranhado nos picos altos, mesmo quando a pausa está limpa. Saturação do microfone, pré ou conversor. | Confira a forma de onda e sequências de amostras no limite. Saturação analógica pode ocorrer abaixo do teto digital. Prefira outra tomada, reduza o ganho na captação ou experimente de-clip na cópia. Baixar o volume depois preserva o achatamento. |
| “S”, “CH”, “F” ou respiração incomodam, com pausas limpas. | Compare a mesma consoante na fonte e no bruto do Qwen. Se houver excesso localizado, teste de-esser dinâmico na faixa daquela voz, com poucos dB, e escute o resíduo. Para respiração natural, recupere outra tomada ou faça automação local de ganho. |
| Voz distante ou som muda ao converter estéreo para mono. Sala reverberante, um canal mais ruidoso ou cancelamento entre canais. | Ouça esquerdo, direito e a soma. Compare a voz ao fundo com volumes equivalentes. Use o canal mais limpo ou uma tomada mais próxima. Reverberação aparece como cauda após palavras. |
| Só um perfil chia, ou só com a guia de atuação ativa. Janela curta, contaminada, saturada ou antiga no cache. | Escute os segundos exatos da janela e confira sua transcrição. No caso dos 1,26 s relatados, a duração isolada não identifica chiado. Teste outra janela autorizada da mesma pessoa, preferencialmente de uma fonte sem compressão. Recrie apenas o perfil derivado que precisa da mudança. |
| A gravação parece limpa, mas o chiado nasce no WAV bruto do Qwen. Pode acompanhar vogais, um personagem, a guia ou o modo de inferência. | Gere uma frase fixa com a mesma voz, guia, linguagem, amostragem e seed quando suportada. Compare Turbo Mixed e Equilibrado INT8 com seis threads e repita para excluir variação entre tomadas. Teste a guia em um segundo par. INT8/INT4 identificam a precisão interna dos pesos. O WAV desta rota é PCM16 a 24 kHz. Um modo precisa repetir o defeito para ser apontado como fator. [Modelo oficial Qwen](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-Base) |

## Causas no acabamento, na montagem e na escuta

| Primeira etapa em que o som muda | Como confirmar e corrigir |
| --- | --- |
| O BVI, o equalizador de presença ou o ganho final deixam o fundo evidente. | Compare bruto e processado da mesma inferência com a fala no mesmo nível. Desative uma etapa por vez. Se o fundo subir em relação à voz, reveja ganho de compensação, realce de agudos, compressor ou ganho automático. Quando o fundo já existir na entrada, trate antes da etapa que o amplifica. |
| O fundo respira nos intervalos ou vira som metálico depois do tratamento. | Um gate pode abrir e fechar sobre a respiração. Uma redução espectral forte pode produzir pequenos assobios móveis. Escute o resíduo, reduza a intensidade e procure dois redutores ativos em cascata, incluindo o controle de ruído do clipe no exportador. |
| Os estalos coincidem com emendas, pacotes PCM ou mudanças de sala entre falas. | Ouça cada parte antes da junção. Compare contagem de frames, continuidade dos canais, sinal/amplitude PCM, alinhamento de bytes e valor das amostras nos dois lados da emenda. Corrija a leitura se houver bytes perdidos. Se a causa for um salto real na emenda, teste uma transição de poucos milissegundos, preservando a consoante. |
| Há apitos, granulação ou “água” após exportar, converter ou aplicar pitch. | Compare o WAV nativo com um WAV PCM do projeto e com o áudio decodificado do MP4, no mesmo trecho. Confira taxa declarada, reamostragem, saturação entre amostras e qualidade do codificador. Evite recodificações sucessivas com perdas. Para troca de profundidade, confira escala, sinal e dither. Dither costuma ser um fundo baixo. [Reamostragem FFmpeg](https://www.ffmpeg.org/ffmpeg-resampler.html) · [Áudio com perdas e clipping](https://izotope.com/community/blog/avoid-artifacts-with-clip-free-compression-in-rx-7) |
| Só chia na timeline ou quando outras faixas entram. | Sole a voz e compare com a mixagem. Procure ambientes e takes duplicados, somas com clipping, ganho da faixa e efeitos exclusivos do caminho de reprodução. Preserve o projeto ao testar. |
| Só acontece num fone, caixa, saída Bluetooth ou enquanto o PC está ocupado. | Abra o mesmo WAV em outro player e dispositivo. Se o clique muda de posição a cada reprodução, investigue buffer, driver, aprimoramentos e dispositivo de saída. Se ficar gravado no mesmo frame, volte ao arquivo ou à montagem. [Suporte Focusrite](https://support.focusrite.com/hc/en-gb/articles/23199757297298-Troubleshooting-glitchy-audio-on-Windows) |

**Ruído variável e música de fundo.** Se várias fontes ocupam as mesmas frequências da fala, a separação se torna ambígua. Uma referência mais limpa tem prioridade. Antes de aceitar um restaurador adaptativo, compare o ataque das palavras e a identidade vocal com a fonte autorizada.

## Como funciona a correção

A ferramenta divide o sinal em janelas, estima potência por frequência e procura pausas com pouca energia na faixa de voz. No modo automático, exige pelo menos três grupos consistentes, com uma região de fala entre as observações. O teste também examina se o ruído se espalha por muitas frequências. Um fundo digitalmente silencioso, uma única linha tonal ou uma amostra insuficiente pode resultar em cópia idêntica à entrada.

O ganho depende da relação entre a potência local e a potência do ruído medido. A redução aumenta onde o fundo domina e diminui onde a consoante domina. A transição começa em 1,5 kHz e chega à força selecionada em 3,5 kHz. O teto nominal de atenuação por frequência é de 10 dB no modo moderado e de 16 dB no forte. As janelas têm sobreposição e a reconstrução mantém a contagem de amostras, a taxa e os canais. Em estéreo, cada canal recebe sua própria decisão.

| Ensaio de 7,20 s com a mesma fala sintética e fundo adicionado | Sem tratamento | Moderado | Forte |
| --- | ---: | ---: | ---: |
| Agudos na mesma pausa, 4 a 10 kHz | −36,17 dBFS | −45,39 dBFS | −48,65 dBFS |
| Redução medida nessa pausa | referência | 9,22 dB | 12,48 dB |
| Ganho de SNR total contra a fonte limpa conhecida | referência | 6,35 dB | 7,55 dB |

A fala de teste veio do Flite e contém vários sons de “s” e “sh”. Foram comparados o mesmo WAV e a mesma realização de ruído com semente fixa. O ensaio com a voz limpa e o ensaio com um apito a 5,5 kHz produziram cópias idênticas às respectivas entradas. Em um teste separado, com uma fricativa artificial e fundo conhecidos, a energia de 4 a 10 kHz no centro da fricativa variou menos de 0,01 dB no modo forte. Esses números descrevem os sinais ensaiados. Vozes sussurradas, pausas digitalmente silenciosas com ruído apenas nas vogais e ruídos variáveis exigem escuta específica.

**No editor.** Os controles ficam em Uma voz e Várias vozes, nos modos Pure C. A opção vem desligada. A análise acontece depois da geração de cada trecho e antes de sua montagem. A preferência integra o cache e a validação de regeneração. Uma tomada muito curta pode não oferecer pausas suficientes. A ferramenta avulsa aceita a narração completa ou um intervalo de fundo confirmado pelo operador.

## Prova no seu PC

**Guarde uma única inferência para diagnosticar o acabamento.** Na alpha.5, capture temporariamente a saída PCM bruta e a saída BVI da mesma tomada. Depois, se necessário, compare WAV da timeline e áudio decodificado da exportação. Se as etapas deslocarem o tempo, marque a mesma pausa e a mesma frase pelos seus novos instantes. A captura de referência e a fala sintetizada são sinais diferentes e devem ser examinadas separadamente.

**Meça o fundo em relação à fala.** Em cada etapa, subtraia do nível RMS dos agudos da pausa o RMS de uma passagem falada, ambos em dBFS e no mesmo canal. Exemplo: pausa a −48 dBFS e fala a −18 dBFS dão −30 dB relativos. Se ambos subirem 6 dB, a relação continua −30 dB. Se só a pausa subir 6 dB, o fundo ficou 6 dB mais exposto. Use também o resíduo e a comparação auditiva com o volume da voz igualado.

**Use os dois tipos de escuta.** Primeiro escute a pausa, depois uma frase como “A chave caiu. A sala ficou em silêncio.”. Aceite o ajuste quando o “ssss” constante diminuir, os finais das palavras continuarem reconhecíveis e o resíduo soar como fundo. Se aparecerem sílabas, perda do ar da voz ou novos apitos, reduza a intensidade ou volte à entrada. Se a pausa estiver limpa e a vogal já nascer áspera no Qwen, siga o teste de motor e referência da página de causas na síntese.

**Teste imediato.** Extraia o ZIP e arraste uma cópia de trabalho do WAV sobre TRATAR_UM_WAV.cmd. O comando usa o Python e o NumPy instalados pelo Berofel, em modo moderado. Para a comparação por etapas, uso de pausa manual, modo forte e escuta do resíduo, os comandos estão em LEIA_PRIMEIRO.md no pacote. O utilitário aceita WAV PCM16 mono ou estéreo entre 12 e 96 kHz e recusa sobrescrever arquivos. A fonte e os perfis permanecem no PC.

**Limite desta medição.** O código foi integrado sobre o commit disponível ae71bb1. A instalação Windows descrita no relatório usa a alpha.5 em 0c7f00a, com mudanças locais de BVI e ICL. A ausência do WAV problemático nesta sessão deixa a atribuição da causa e o resultado auditivo nas suas vozes em aberto. A ferramenta avulsa funciona antes da integração, usando o arquivo que já apresenta o problema.
