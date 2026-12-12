# Guia ICL híbrida experimental

O recurso opcional `hybrid-icl-experimental` está disponível somente no Original
Qwen3-TTS Base Python local. O worker prepara o x-vector do perfil de identidade
em modo `x_vector_only_mode=True`, prepara `ref_code` e `ref_text` da guia
revisada em modo ICL e monta um `VoiceClonePromptItem` com esses campos
combinados. A versão local `qwen-tts 0.1.1` declara os campos usados; a qualidade
da composição entre gravações distintas não é garantida pelo upstream.

O recurso inicia desligado. Exige perfis locais autorizados, idioma compatível,
confirmação de que ambas as gravações são da mesma pessoa e confirmação manual
da transcrição literal da janela que o analisador selecionou. O worker valida
embedding, códigos, texto e flags antes de chamar `generate_voice_clone`; não
faz fallback silencioso. Pure C e Q4 não recebem essa opção.

O cache do prompt possui chave separada por modelo/runtime, hashes das duas
gravações e do texto, janelas e modo. Os tensores ficam em NPZ com
`allow_pickle=False`; a transcrição permanece somente no cache local privado do
prompt. WAVs de referência não são alterados. Nenhum áudio é reproduzido
automaticamente.

Este modo é uma hipótese de condicionamento por inferência com pesos congelados.
Os códigos acústicos da guia também podem influenciar timbre e dicção. Não é
treinamento, não demonstra separação perceptiva de identidade e estilo, e só
deve ser considerado após comparação A/B com voz autorizada e avaliação humana.
