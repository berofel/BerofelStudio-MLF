# Medições do Berofel FX Engine 1.0

Windows x64, AMD Family 25 Model 80, 16 CPUs lógicas, 15.743 MiB de RAM visível. FFmpeg instalado `N-128837-g986bab2b47-20261112`. Comparação sequencial com mídia sintética. Amostra de 6 s, 1280×720 a 30 FPS, H.264 e áudio AAC. Exportação H.264 720p. Prévia de 640×360 a 24 FPS. A pilha aplica desfoque, colorização quente e zoom animado. Os FPS são vazão bruta do pipe de prévia, antes do relógio de apresentação do Qt.

| Medição | Sem FX | Três FX |
|---|---:|---:|
| Latência do pipe até o primeiro quadro | 74,7 ms | 96,0 ms |
| Janela de prévia de 6 s | 0,731 s | 1,529 s |
| Vazão calculada, 144 quadros | 197,0 FPS | 94,2 FPS |
| Memória de prévia média / pico amostrados | 120 / 139 MiB | 126 / 137 MiB |
| CPU de prévia, média em núcleos ocupados | 2,37 | 2,16 |
| Exportação | 1,144 s | 6,964 s |
| Memória de exportação média / pico amostrados | 236 / 272 MiB | 278 / 302 MiB |
| CPU de exportação, média em núcleos ocupados | 3,65 | 2,31 |

A primeira preparação de grafo demorou 147 ms, incluindo sondas frias do FFmpeg. A preparação seguinte demorou 6,7 ms. O seek com FX demorou 164 ms sem cache. O mesmo quadro foi lido em 6,3 ms e produziu os mesmos bytes. O RSS inclui o Python do benchmark e os processos filhos amostrados, com intervalo de 18 ms. A aplicação do preset em 300 clipes, incluindo o refresh na janela Qt nativa, demorou 88,7 ms em uma execução separada. A confirmação de memória e FPS desse caso se limita ao processamento listado na tabela.

| Caso com três FX | Janela da timeline | Tempo de processamento | Pico RSS |
|---|---:|---:|---:|
| 100 cortes | 2 s | 0,719 s | 450 MiB |
| 300 cortes | 2 s | 0,710 s | 451 MiB |
| 500 cortes | 2 s | 0,711 s | 454 MiB |
| Projeto de 20 min, 500 clipes | 0,375 s | 0,125 s | 76 MiB |
| Projeto de 60 min, 500 clipes | 0,375 s | 0,086 s | 73 MiB |

Nos dois últimos casos, os quadros vêm de uma fonte sintética compacta de 80 minutos, consultada a partir de 79min50s. São testes de acesso e prévia por janela. A primeira implementação filtrava a resolução de fonte na prévia e levou 5,741 s para a mesma pilha leve de seis segundos. Aplicar o teto da resolução antes dos efeitos e compartilhar extração de alfa reduziu esse tempo a 1,529 s. A exportação mantém a resolução do projeto e tem custo substancial com a pilha.

A sonda nativa de Vulkan habilitou hflip e vflip. O teste de composição com as duas operações passou na tolerância de até 3 valores de código por canal. O teste comparou bytes de quadros em composição real e a sonda compara RGBA exato em três quadros. FFmpeg foi executado no sistema e os testes de render verificaram LUT, máscara/transparência em duas trilhas, reversão, 4K com fonte VFR e sem áudio, e uma junção em 24, 25, 30 e 60 FPS.

As tabelas registram uma passagem após o ajuste, sem extrapolar desempenho para máquinas de 4 GB, mídia pessoal, HDR ou exportações integrais de longa duração. Reproduza com `python scripts/benchmark_fx_engine.py --output ARQUIVO_NOVO.json`. Consulte [o contrato do motor](../BEROFEL_FX_ENGINE.md).

A suíte Windows executou 1.066 testes. Houve 1.060 aprovações e 6 testes ignorados. `compileall` e a verificação de espaços do Git passaram. A janela Qt foi aberta pelo backend nativo `windows`. O teste de interface aplicou um efeito, redimensionou uma transição, salvou e reabriu o projeto.
