# 0001: ASR runs as external services; Votype only orchestrates

Date: 2026-10-01. Status: accepted.

## Context

Votype loaded SenseVoice and faster-whisper in-process (PyTorch, about 2.3 GB VRAM) and polished through an SSH proxy with several fallback layers (retries, alternate models, vocab regex, question guard). Transcription quality had dropped, and the layers made failures hard to see and fix.

An ablation study on 120 real recordings showed which parts matter: the secondary (English-strong) ASR and a hand-written term list do; the vocab regex, auto-learned glossary, filler regex, question guard and minimum-length skip do not. A benchmark on 39 real recordings with user-corrected references compared ways to serve the two ASR models.

## Decision

- Both ASR models run as separate third-party servers (in `~/code/asr-services`, not in this repo): SenseVoice on CPU through FunASR's native C++ server, Whisper small q8_0 on GPU through whisper.cpp with flash attention disabled. Votype calls them over an OpenAI-compatible HTTP API.
- Votype sends each Recording to both at once, sends the Transcript to the Polishing endpoint in one request, and types the result.
- No retries, no fallback to other services, no keeping services alive. Failures are reported. Two exceptions keep text flowing: if the secondary ASR fails, the primary text is polished alone; if Polish fails, the primary text is typed.

## Consequences

- VRAM drops from 2.3 GB to 0.67-1.09 GB. Final character error rate after Polish is 10.0% vs 9.2% before (within run-to-run noise of 9.4-10.8%), English-term recall is unchanged at 82.1%, and ASR latency rises from 0.55 s to 0.76 s on average.
- Votype loses its heavy dependencies and its tests can use fake HTTP services.
- Votype depends on two more processes being up. That is accepted: they run as systemd services with automatic restart, and an outage is visible as an error instead of being masked.
- Rejected: both models on CPU (+3.6 s per utterance); vLLM (one model per process, reserves most of the VRAM, no SenseVoice support); keeping models in-process (the VRAM and dependency weight this decision removes).
