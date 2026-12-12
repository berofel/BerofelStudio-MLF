# BVI 3.1 — validação local

Execução curta com a referência autorizada de dublagem Chaves, roteiro
`demo_plan.json` (duas palavras com caractere de substituição foram reparadas
somente na cópia em memória), Pure C e seed 42. Foram criadas saídas privadas
em `%TEMP%`; os hashes de voz/áudio e as gravações não foram adicionados ao Git.
Os tempos são desta máquina e desta execução, não um benchmark repetido.

| Motor | Variante | Duração WAV | Inferência | Parede de síntese/atuação | RTF inferência* | Parakeet WER/CER |
|---|---|---:|---:|---:|---:|---:|
| Equilibrado INT8 | A neutra | 14,00 s | 11,99 s | 17,58 s | 0,856 | 0,0 / 0,0 |
| Equilibrado INT8 | C acústica | 14,83 s | 12,01 s | 13,43 s | 0,810 | 0,0 / 0,0 |
| Turbo INT8/INT4 | A neutra | 14,32 s | 11,93 s | 17,83 s | 0,833 | 0,0 / 0,0 |
| Turbo INT8/INT4 | C acústica | 15,20 s | 11,46 s | 12,89 s | 0,754 | 0,0 / 0,0 |

\* RTF de inferência aqui divide o tempo somado de geração pela duração do WAV
final; C inclui as pausas entre unidades no denominador. A parede não inclui a
verificação Parakeet. Os resultados são uma única execução, sem alegação de
superioridade perceptiva.

## Resultado técnico de C

Nas cinco unidades de ambos os motores, o pitch dinâmico foi retido após a
medição YIN posterior e os WAVs preservaram o número de frames de cada unidade.
Na execução Equilibrada, a concordância média de direção foi 0,986; o erro
mediano entre curva pedida e medida mudou de 1,147 para 0,090 semitom. No Turbo,
foi 0,989 e o erro mediano mudou de 0,738 para 0,072 semitom. Isso valida um
efeito acústico mensurável nas amostras, não a naturalidade, emoção ou identidade.

O Parakeet local completou a verificação das quatro versões A/C com WER e CER
iguais a zero para este roteiro. Isso comprova correspondência textual nesta
amostra curta, não qualidade fonética geral.

## Bloqueios e interpretação

* B (direções neurais por trecho) não foi executada: os seis vetores revisados
  (`dir_joy`, `dir_sad`, `dir_ang`, `dir_fear`, `dir_surprise`, `dir_disgust`)
  não estavam instalados localmente e o acesso de rede foi bloqueado. Nenhuma
  amostra neutra foi rotulada como neural.
* C utilizou fallback neural neutro, mais curva dinâmica de pitch, envelope de
  ganho e pausas configuradas. O relatório identifica esse fallback por unidade.
* A sonda de FFmpeg verificou tons sintéticos de 150 Hz com mudanças de +3/-3
  semitons, duração preservada e erro de frequência dentro de 5 Hz. A sonda
  sozinha não prova aplicação em fala; a confirmação em fala veio da medição
  YIN antes/depois das cinco unidades.
* A validação auditiva e a preservação perceptiva da voz continuam pendentes do
  proprietário. Não foi reproduzido áudio automaticamente.

Relatórios e arquivos para escuta ficam localmente nas pastas temporárias
`Berofel_BVI31_20261126_balanced_run3` e `Berofel_BVI31_20261126_turbo`.
