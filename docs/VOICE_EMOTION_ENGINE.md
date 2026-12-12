# Motor de interpretação emocional e de estilo vocal

> Atualização BVI 2.1: o plano agora é aplicado à geração local conforme
> [`BVI_2_1_IMPLEMENTACAO.md`](BVI_2_1_IMPLEMENTACAO.md). As observações abaixo
> sobre o comportamento consultivo descrevem a baseline anterior; os limites
> de capacidades continuam valendo para a build instalada.

## Estado atual

O Berofel Studio possui um interpretador determinístico de texto em português
brasileiro em `berofel/services/voice_intelligence/narrative_interpreter.py`.
Ele produz metadados consultivos por sentença; não é um classificador acústico,
não é um modelo treinado e não altera a síntese do áudio.

O contrato distingue agora `emotion` (rótulo emocional básico) de `style`
(interpretação narrativa). A versão do esquema é `INTERPRETER_VERSION = 2`.
Os alvos `speed_target`, `melodic_range_target` e `pause_target` são valores
relativos para uma futura integração, não comandos encaminhados ao Qwen.
`prosody_application` permanece
`analysis_only_backend_capability_unverified`.

## Regras implementadas

- Emoções básicas usam pistas lexicais conservadoras, pontuação, modificadores
  simples de intensidade e uma verificação local de negação. A confiança é
  heurística, não uma probabilidade calibrada.
- `suspense` requer uma pista de suspense na frase e evidência adicional nas
  frases imediatamente vizinhas ou no contexto de medo. Isso permite que uma
  frase de preparação herde evidência da revelação próxima, sem rotular cada
  palavra ambígua isoladamente.
- `euphoria` exige emoção de alegria, pista eufórica local e mais de uma pista
  de euforia junto a ênfase exclamativa no contexto de até três sentenças.
- `sarcasm` exige um marcador discursivo explícito ou contraste entre expressão
  positiva e resultado negativo. Um elogio literal isolado não é suficiente.
- Humor e confiança podem receber os estilos consultivos `humorous` e
  `documentary`; nos demais casos o estilo acompanha o rótulo emocional.
- Evidências lexicais são anexadas ao resultado para depuração. Os offsets de
  cada sentença continuam apontando para o texto original.

Os fatores prosódicos relativos são apenas anotações do plano. Nenhuma
velocidade, pausa, emoção ou pitch é alterado na saída WAV por este interpretador.

## Integração e limites do backend

A geração continua usando o backend escolhido pelo usuário: Pure C INT8 ou
Mixed CPU, com Qwen3-TTS 0.6B. A versão instalada do servidor HTTP não demonstrou
efeito observável do campo de emoção por requisição. Consequentemente, o plano
não é convertido em tags, mudanças de velocidade por sentença ou parâmetros
inventados. O recurso de estilo por áudio de exemplo é separado, opcional e
inicializado no servidor; sua diferença de saída não prova melhoria perceptiva.

Qualquer integração que venha a alterar a síntese exige detecção de capacidade
compatível com o executável/modelo em uso, testes de saída real, comparação de
identidade vocal e revisão auditiva. Sem evidência, o modo neutro atual é
preservado.

## Validação disponível

`tests/test_voice_intelligence.py` cobre negação, fallback neutro, offsets de
origem, suspense com contexto adjacente, contraste sarcástico, euforia e a
garantia de que os alvos continuam consultivos. Esses testes verificam a regra
determinística; não medem se a voz sintetizada soa realmente suspensa, eufórica
ou sarcástica. Essa validação auditiva permanece pendente.

Esta implementação usa a transcrição/texto já existente e não chama Whisper,
Faster-Whisper, outro ASR, LLM, API ou serviço de rede.
