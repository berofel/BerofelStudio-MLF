# BVI 3.3 Auto Studio

BVI 3.3 is an optional, non-destructive post-stage for an assembled BVI 3.1 narration. It replaces the BVI 3.2 final treatment when selected; the two Auto Studio versions are never stacked. BVI 3.2 remains available in the narration panel as a rollback option.

## Pipeline

`Qwen per unit → BVI 3.1 acting → assembly with measured sample spans → BVI 3.3 → output library/timeline`

The BVI 3.1 WAV and schema-v2 segment manifest remain unchanged. A successful BVI 3.3 result is written as a new PCM16 mono 24 kHz WAV with a `.wav.bvi33.json` sidecar. The sidecar binds the input/output hashes, sample mapping, runtime fingerprint, configuration and segment metadata. Failed or review results leave BVI 3.1 selected. The existing master path is not silently chained after a BVI 3.3 review or error.

## Parakeet verification

The optional **Conferir conteúdo com Parakeet (mais lento)** setting uses the installed Parakeet TDT v3 INT8 CPU adapter. It loads one Parakeet model for the before/after checks, reuses real word timestamps at 24 kHz sample offsets, and accepts a result only when the ASR comparison finds no new recognized divergence. If ASR is absent or inconclusive, the host preserves BVI 3.1 and reports review/fallback. This is an ASR regression check, not proof of perfect pronunciation.

With verification off, BVI 3.3 does not invent word timestamps or mark content as verified. Automatic denoising requires verified noise evidence; if there are no suitable measured regions or complete ASR-aligned stationary gaps, denoising is skipped. Matched EQ is also skipped unless a comparable approved voice/style calibration exists. Voice identity and emotion remain perceptually unverified.

The output writer and cache are non-destructive. Cache reuse requires valid input, output and sidecar hashes. Cancellation or an exception removes an unpublished temporary result. No playback is started.

## Interface

The narration panel defaults to BVI 3.3 for new settings and persists the selected version. Existing settings remain editable. To roll back, choose **BVI 3.2 · versão anterior**. BVI 3.3 only runs when BVI 3.1 acting is enabled. It does not change Qwen Equilibrado/Turbo, emotion strengths, the Parakeet model, or synthesis settings.

## Validation limits

The bundled core tests and editor regression suite validate algorithms, sample/frame mapping, publication, cache, cancellation/fallback paths and UI selection. A local check on an existing 23.28-second Qwen WAV exercised the Windows FFmpeg loudness meter and the BVI 3.3 file integration, preserved all 558,720 samples, and completed in under one second. That file had no BVI 3.1 segment manifest or verified noise sample, so the test correctly skipped denoising and does not establish audible noise reduction, voice identity, pronunciation, or emotional quality. Human listening on the user's intended voice remains required.
