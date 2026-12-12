# Agrupamento seguro e revisão de perfil vocal

O pipeline BVI 3.1 planeja unidades para atuação, mas sintetizar cada frase compatível em uma requisição independente reinicia o contexto linguístico/acústico do gerador. `group_adjacent_units` une somente vizinhos com pedido de interpretação idêntico; preserva spans e pontuação originais e recusa unidade manual, foco explícito, quebra forçada ou grupo acima de 360 caracteres. Após síntese, a unidade agrupada mantém os índices das frases fonte no sidecar v2.

`profile_review` resume medidas já calculadas pelo analisador de referência. Quando VAD e energia audível estão disponíveis, usa a menor estimativa como duração útil conservadora. Menos de 3 segundos produz `review_short_reference`, nunca bloqueio nem alegação de fidelidade. O resumo acompanha o manifesto da geração; não altera o cadastro vocal nem os vetores privados.

A execução real de 26/11/2026 agrupou 4 unidades do mesmo roteiro em 1 requisição Turbo. O Parakeet encontrou uma substituição, sem omissões. Como as execuções não possuíam seed pareada, duração e tempo são observações, não prova causal de melhoria perceptiva. A validação auditiva continua manual.
