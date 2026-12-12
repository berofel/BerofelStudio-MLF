# Berofel Context Engine 1.0 no editor

O núcleo fornecido em `Berofel_Context_Engine_1.0.zip` está em
`berofel/services/context_engine.py` (versão interna `1.0.0`). A ação
**Contexto** do painel de edição automática o executa no worker existente,
após obter palavras do cache Parakeet e pausas do fluxo Silero. O núcleo não
abre mídia, não transcreve e não acessa a rede.

`automatic_cleanup._bce_context_candidates` reutiliza a segmentação por
pontuação e pausa já usada pelo editor. Cada unidade guarda texto e tempos
inteiros em milissegundos da mídia original. Clipes vizinhos entram somente
se forem contíguos na origem e na timeline, na mesma mídia/faixa/velocidade,
com palavras já persistidas; suas unidades são contexto não editável.
O cache de decisões inclui a versão do motor, unidades, intensidade, grupos
lexicais e relógio do clipe. Cancelamentos não são armazenados.

As sugestões seguem o fluxo existente de revisão, validação de escopo e Undo.
A imagem não é considerada removível sem confirmação explícita. Decisões do
BCE aparecem como revisão individual, desmarcadas por padrão. Os detectores
anteriores de reformulação continuam protegendo os casos que já reconheciam;
um candidato BCE sobreposto a esses casos não é duplicado.
Ao aprovar, `context_review.frame_checked_context_choices` converte somente
essas sugestões para frames da timeline e recusa limites que atinjam outra
palavra ou criem sobreposição. O hash do estado editável invalida a sugestão
se a timeline ou a transcrição mudar antes da aplicação.

Verificação local: os 13 testes do pacote passaram; `run_bce.py exemplo.json`
mostrou correção numérica para revisão, repetição literal candidata a corte e
condição preservada. O benchmark sintético do pacote mediu 0,091 s para mil
decisões no Python local. Esses números não medem a qualidade editorial de um
vídeo real nem incluem Parakeet ou Silero.

Ainda é necessária comparação com mídias autorizadas de gameplay, tutorial,
entrevista e história e com o corte humano do vídeo de 1h20, quando esses
materiais estiverem disponíveis. Não há mídia de teste real neste checkout;
os testes de qualidade editorial permanecem limitados a casos sintéticos.
