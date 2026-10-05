# 0001: ASR runs as external services; Votype only orchestrates

Date: 2026-10-01. Status: accepted.

## Context

Votype loaded SenseVoice and faster-whisper in-process (PyTorch, about 2.3 GB VRAM) and polished through an SSH proxy with several fallback layers (retries, alternate models, vocab regex, question guard). Transcription quality had dropped, and the layers made failures hard to see and fix.

An ablation study on 120 real recordings showed which parts matter: the secondary (English-strong) ASR and a hand-written term list do; the vocab regex, auto-learned glossary, filler regex, question guard and minimum-length skip do not. A benchmark on 39 real recordings with user-corrected references compared ways to serve the two ASR models.

## Decision

- Both ASR models run as separate third-party servers (in `~/code/asr-services`, not in this repo): SenseVoice on CPU through FunASR's native C++ server, Whisper small q8_0 on GPU through whisper.cpp with flash attention disabled. Votype calls them over an OpenAI-compatible HTTP API.
- Votype sends each Recording to both at once, sends the Transcript to the Polishing endpoint in one request, and types the result.
- No retries, no fallback to other services, no keeping services alive. Failures are reported. Two exceptions keep text flowing: if the secondary ASR fails, the primary text is polished alone; if Polish fails, the primary text is typed. (Amended 2026-10-05, user decision for R1: an ASR request for a piece of a long Recording is retried three times before its failure is reported, and the other pieces' text is still typed; a Recording that needs no cutting is still sent once.)

## Consequences

- VRAM drops from 2.3 GB to 0.67-1.09 GB. Final character error rate after Polish is 10.0% vs 9.2% before (within run-to-run noise of 9.4-10.8%), English-term recall is unchanged at 82.1%, and ASR latency rises from 0.55 s to 0.76 s on average.
- Votype loses its heavy dependencies. Its tests MAY use fake HTTP services to reach failure paths quickly, but fakes never replace tests against the real services: every behaviour that only the real services can show (e.g. long Recordings, the services' limits, real audio quality, real latency) is tested before release against the real ASR services with real Recordings. (Amended 2026-10-05: reading this line as "fakes only" let the long-Recording regression test be dropped in the rewrite and Recordings over 300 s be rejected.)
- Votype depends on two more processes being up. That is accepted: they run as systemd services with automatic restart, and an outage is visible as an error instead of being masked.
- Rejected: both models on CPU (+3.6 s per utterance); vLLM (one model per process, reserves most of the VRAM, no SenseVoice support); keeping models in-process (the VRAM and dependency weight this decision removes).
