# BVI 3.4 Clone Fidelity Engine

## Integração

O núcleo fornecido foi integrado em `berofel/services/voice_intelligence/bvi34.py`.
Ele mantém as rotinas determinísticas de referência, vetores, espectro, identidade,
comparação de trials, proteção DSP e registros imutáveis do pacote original.
O teste fornecido foi adaptado para importar o namespace do BerofelStudio.

`bvi34_integration.py` conecta o diagnóstico manual já existente de x-vectors
Pure C às funções espectrais do núcleo. A comparação permanece sob demanda no
botão **Comparar identidade vocal**: prepara cópias mono float32/24 kHz limitadas
a 120 segundos por arquivo e calcula características dos dois áudios. Não altera
WAV, perfil, parâmetros, cache de geração ou estado de aprovação; não inicia
reprodução.

## Estado e limitações

Uma amostra de referência e uma saída não formam calibração held-out. Por isso a
interface informa `identidade não verificada` e `calibração pendente`. Não se
cria Scope com hashes inventados, não se promove configuração e não se chama a
similaridade do encoder de fidelidade perceptiva. O relatório transitório inclui
hashes dos arquivos e estatísticas espectrais, sem caminhos, PCM, transcrição ou
vetores. Os arquivos pessoais permanecem locais.

A geração normal segue no Pure C escolhido (Equilibrado INT8 ou Turbo Mixed) e
mantém BVI 3.1/3.3 inalterados. A integração não aplica correção de timbre nem
DSP adicional. A comparação existente extrai a saída e referência com o encoder
Pure C real e restaura a configuração do servidor. Avaliação auditiva continua
sendo necessária antes de qualquer aprovação.

## Validação

Os testes do núcleo fornecido e os testes de integração verificam contratos,
relatórios não classificados, privacidade, áudio não destrutivo e comportamento
sem autoplay. Esses testes não demonstram melhora vocal. O diagnóstico real de
Pure C depende de acionamento manual com perfil autorizado e narração da mesma
voz; nenhum conjunto de referências independentes foi calibrado nesta alteração.
