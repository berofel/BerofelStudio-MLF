# BVI 3.2 Auto Studio

O Auto Studio é um pós-processamento local opcional da narração BVI 3.1. Ele recebe o WAV completo já atuado e montado, antes da antiga masterização, e roda uma vez por narração. O WAV BVI 3.1 não é sobrescrito.

## Fluxo e fallback

`Qwen por unidade → atuação BVI 3.1 → montagem e pausas → BVI 3.2 → biblioteca/timeline`

O Auto Studio é ativado pelo controle **Tratamento automático de voz · BVI 3.2 Auto Studio**. Ele só se aplica quando a atuação BVI 3.1 está habilitada. Uma saída nova só é publicada depois da validação de PCM16 mono 24 kHz, duração, hashes e sidecar. Se a análise rejeitar ou não alterar o sinal, ou se ocorrer erro, o editor mantém o WAV BVI 3.1; se a masterização anterior foi solicitada, ela permanece como fallback.

Os limites reais de cada unidade são medidos em amostras pelo assembler. O silêncio digital inserido entre unidades não é usado como amostra de ruído. Sem regiões reais suficientes, a redução espectral é ignorada e o relatório informa `insufficient_noise_evidence`. Isso não demonstra remoção de chiado durante fala.

O sidecar `.wav.bvi32.json` guarda hashes, offsets, operações e métricas heurísticas. Não guarda caminhos de referências vocais, áudio de referência ou embeddings. A cache é identificada por entrada, manifesto, configuração, backend e binário FFmpeg; uma saída só é reutilizada após validar seu hash.

## Limitações

- O DSP não mede identidade perceptiva e não corrige pronúncia.
- O equalizador/de-esser calibrado permanece inativo sem referência fonética e estilisticamente comparável.
- A estimativa automática de ruído nas bordas é heurística; uma redução em pausas não comprova redução de ruído sobre fala.
- A masterização usa medição FFmpeg quando disponível; sem medidor, o relatório não declara conformidade LUFS/true peak.
- A avaliação final de chiado, continuidade, identidade, emoção e pronúncia requer escuta humana.
