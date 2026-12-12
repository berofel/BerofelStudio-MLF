# Motor BVI 3 integrado

## Origem e escopo

O pacote `BVI_3_motor.zip`, fornecido pelo proprietário do BerofelStudio, foi integrado em `berofel/services/voice_intelligence/bvi3/`. O código permanece um motor Python interno; não foram adicionados modelos, pesos, serviços de nuvem ou um segundo backend de síntese. O teste de referência está em `tests/test_bvi3_engine.py` e os adaptadores do editor em `bvi3_adapter.py`.

O modo **Desativada** continua preservando a síntese anterior. Os modos existentes **Automática** e **Manual** agora produzem planejamento pelo diretor BVI 3 para roteiros em português brasileiro. O serviço de narração continua escolhendo Equilibrado/Turbo e chamando o Pure C existente.

## Aplicação real e limites do runtime

- O plano inclui offsets originais, estilo, emoção heurística, intensidade e evidências por sentença.
- A sessão Pure C continua com um condicionamento neural global por geração. O runtime HTTP instalado não demonstrou troca de x-vector por frase; o editor não anuncia esse recurso.
- Quando a saída é WAV mono PCM16 válida, `bvi3_adapter.apply_to_wav` usa o analisador acústico e o DSP do pacote, grava uma nova saída e preserva o WAV bruto. Alterações de pitch dinâmico ficam desativadas, a menos que o chamador as habilite; o teste do FFmpeg distribuído não confirmou a execução dinâmica e essa limitação é reportada.
- Arquivos com formato não suportado ficam intactos e recebem status/razão de indisponibilidade. Nenhum timestamp ou alinhamento por palavra é inferido pelo BVI 3.
- Narrações longas mantêm os limites exatos de amostras do manifesto existente; cada bloco agrega seu planejamento BVI 3 como campo opcional compatível com leitores do manifesto v2.
- O painel mostra o mecanismo neural retornado pelo runtime e separa essa informação do DSP acústico. A semelhança geométrica do x-vector não é apresentada como fidelidade vocal perceptiva.
- A pasta de direções emocionais do Pure C foi verificada e não contém arquivos `dir_*.bin`. Portanto, não há transferência neural genérica disponível neste ambiente. O fallback acústico permanece explícito; perfis dedicados da mesma voz continuam usando o resolver existente quando configurados e autorizados.

## Cache, dados pessoais e licença

O motor BVI 3 não persiste áudio, x-vectors ou referências vocais. Os sidecars existentes continuam locais junto ao WAV e contêm texto/timestamps de edição; os campos BVI 3 adicionados são opcionais. Nenhum ativo `dir_*.bin` foi incluído ou baixado.

O ZIP recebido não continha um arquivo de licença/NOTICE próprio. A implementação foi tratada como contribuição fornecida diretamente pelo proprietário. Antes de redistribuição externa, deve-se manter essa procedência registrada e verificar se o pacote original contém trechos de terceiros não identificados.

## Testes executados

No Windows, com Python 3.12 e NumPy/SciPy instalados:

- `tests/test_bvi3_engine.py`: 47 testes executados; 46 aprovados e um skip do teste de pitch FFmpeg porque o filtro não confirmou os comandos em runtime.
- `tests/test_bvi3_adapter.py`: 4 testes aprovados, incluindo processamento PCM não destrutivo e integração simulada do serviço com preservação da saída do backend.
- Suíte integral do editor: `python -m unittest discover -s tests -q` — 769 testes aprovados, 7 skips, em 68,2 s.
- A validação com o FFmpeg empacotado encontrou o filtro `rubberband`, mas a operação de pitch dinâmico BVI 3 retornou `commands_not_confirmed`; o recurso permanece desabilitado por segurança.

Esses testes não substituem uma avaliação auditiva com uma referência autorizada nem uma geração real pelo Qwen Pure C.
