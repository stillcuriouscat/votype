# Votype

Global voice typing for Linux: the user presses a hotkey, speaks, and the polished text is typed into the focused window. Votype only orchestrates: it sends each Recording to two ASR services at once, sends the Transcript to the Polishing endpoint, and types the result. When any of them fails, Votype reports the error; it does not retry (except a failed Piece, see below), fall back to another service, or keep services alive. Two exceptions keep text flowing: when the secondary ASR service fails, Votype polishes the primary text alone; when Polish fails, Votype types the primary text. Both still report the error.

## Language

### Voice pipeline

**Recording**:
One audio capture, from the first hotkey press to the second.
_Avoid_: clip, session

**Piece**:
A part of a long Recording's audio, cut at a pause only because an ASR service cannot take the whole Recording at once; each Piece is as long as the services can take. Pieces exist only for the ASR services: their texts are joined in order into one Transcript, and Polish always works on the whole Transcript. A Piece whose ASR request fails is retried at least three times; if it still fails, it is reported and the other Pieces' text is still typed.
_Avoid_: chunk, segment, split

**Transcript**:
The pair of texts the two ASR services return for one Recording: the primary (Chinese-strong) and the secondary (English-strong).
_Avoid_: ASR output, raw text

**ASR service**:
An external service, reached by base URL, that turns a Recording into text. Votype uses two: the primary and the secondary. Their base URLs are user settings, changeable from the CLI. Keeping it running is the service's own job, not Votype's.
_Avoid_: ASR backend, ASR module, local model

**ASR model**:
The weights an ASR service runs. Owned and downloaded by the ASR service, never by Votype.
_Avoid_: model (on its own), speech model, weights

**Polish**:
Turning a Transcript into the final text with a single request to the Polishing endpoint, also for a long Recording (one request for the whole Transcript). Polish is also what removes Filler words.
_Avoid_: post-processing, PP, merge, fix

**Short Transcript**:
A Transcript whose primary text has fewer than 15 characters (but at least one letter or digit). Its primary text is typed as the ASR service returned it, without Polish; the 15 characters are counted on that text. A primary text with no letter or digit counts as silence: nothing is typed, whatever the secondary says.
_Avoid_: short sentence, short text, quick path

**Polish off**:
The mode in which each Recording goes only to the Single ASR and its text, converted to Simplified Chinese, is typed without Polish. The Polishing model stays stored for when Polish is turned back on.
_Avoid_: raw mode, no-polish mode, bypass

**Interrupted Recording**:
A Recording whose recorder stopped before the second hotkey press (for example, the microphone was unplugged). What was recorded so far is transcribed and typed as usual, and one notification says the Recording was interrupted.
_Avoid_: crashed recording, partial recording

**Single ASR**:
The one ASR service, chosen by the user from those configured, that serves Polish off. When it fails, nothing is typed.
_Avoid_: fallback ASR, default ASR

**Filler word**:
A sound such as 嗯, 呃 or um that carries no meaning. Only Polish removes Filler words; text typed without Polish keeps them (unlike the Legacy version, which removed them with rules).
_Avoid_: disfluency, verbal tic

**Polishing model**:
The model name, chosen from those the Polishing endpoint offers, that performs Polish. Switchable from both the CLI and the Settings page.
_Avoid_: post-processor, preset, LLM

**Polishing endpoint**:
The OpenAI-compatible base URL that serves Polishing models. An external dependency, not part of this project.
_Avoid_: proxy, tunnel, backend

**Phoneme service**:
An optional external service, reached by base URL, that turns a Recording into IPA phonemes (no tones, no word boundaries). When it is on, its phonemes go into the Polish request as evidence of pronunciation; when it is off or fails, Polish runs without them.
_Avoid_: ZIPA (the model it runs), phone recognizer, G2P

**Settings**:
Everything the user configures: the base URL and on/off state of each ASR service, the Polishing endpoint and the Phoneme service, the Polishing model, the API key file and the ASR and Polish timeouts. Stored only in the settings database under the config root; the code holds no service addresses (a timeout with no row has its built-in default). A change is saved only after every service that is on passes its check; otherwise nothing is saved.
_Avoid_: config, preferences, defaults

**Setup**:
The first-run dialogue (`votype setup`) that fills empty Settings. The primary ASR service must pass its check or Setup fails; any other service may be left empty or, after a failed check, turned off at the user's choice. It does not ask about the timeouts.
_Avoid_: install wizard, onboarding

**Settings page**:
The local web page, opened from the tray, where the user views and changes Settings.
_Avoid_: settings dialog, preferences window

**Term list**:
Hand-maintained spellings of names and jargon given to every Polish request.
_Avoid_: vocab, glossary, hotwords

**Training data**:
The user's Recordings and the per-Recording log of Transcripts and final text, kept for future model training.
_Avoid_: logs, history

### Tests

**End-to-end test**:
A test that runs Votype the way the user does, from start to finish, with real things: the installed Package, real services, a real desktop or microphone. Deleting, replacing or weakening a merged one needs the user's approval.
_Avoid_: E2E smoke (for anything other than the one-Recording smoke test)

**Regression test**:
A test that reproduces a bug that really happened, so it cannot come back; it names the incident (date, commit or ticket). Deleting, replacing or weakening a merged one needs the user's approval.
_Avoid_: repro test

**Unit test**:
A test of one piece of code on its own, with no real outside services. May change without the user's approval.

**Integration test**:
A test of several parts working together, with fake services (for example the real daemon in the sandbox). May change without the user's approval, unless it is also a Regression test.

**Draft test**:
A test on a branch that is not merged into the main line yet. It may change with its design; only merged tests stand for confirmed requirements.

### Release lifecycle

**Package**:
The one file `votype.deb` that installs, upgrades and removes Votype with `sudo dpkg -i` (or `dpkg -r`). Everything it needs to stop the old daemon and start the new one is inside it and run by dpkg itself.
_Avoid_: installer, release

**Install script**:
Any file other than the Package (a `.sh`, `.py` or similar) that the user would run to install, upgrade or configure Votype. There must be none. Scripts inside the Package that dpkg runs on its own are part of the Package, not install scripts.
_Avoid_: deploy script, setup script

**Legacy version**:
Votype as it was before the 2026-10-02 rewrite. The rewrite is a Refactor, so the Legacy version's behaviour is the reference: anything it did, Votype still does, unless the user decided otherwise.
_Avoid_: old code, v1

**Refactor**:
A change of implementation only: requirements and features stay the same. Behaviour changes only by the user's decision.
_Avoid_: rewrite (as a reason to change behaviour)

**Production**:
The installed package the user runs daily through the hotkey, together with its configuration and Training data.
_Avoid_: live, prod daemon, deployed copy

**Development**:
The source checkout and anything run from it. It runs exactly as the installed package does, on the same default config root (`~/.config/voice-input`); no code rule keeps it off Production. Tests stay off Production by running in the Docker sandbox or the gate container, or on a root of their own (`--root`, `$VOTYPE_ROOT`) (user decision 2026-10-06).
_Avoid_: dev environment, workspace

**Candidate**:
A built package that is not yet installed, run in isolation for the final end-to-end test.
_Avoid_: staging, test daemon, release

**Pre-release check**:
`scripts/pre-release-check` on a Candidate: the sandbox tests, then the Candidate installed with `sudo dpkg -i` over a running Production in the gate container and every desktop test run on that installed system. It never installs anything on the user's computer, so it is a test tool, not an Install script.
_Avoid_: gate (for the whole check), deploy gate, CI

**Deploy**:
The user installing a Candidate that passed its Pre-release check as the new Production, with `sudo dpkg -i`. Only the user triggers it; no script does it for them.
_Avoid_: promote, release, cut over
