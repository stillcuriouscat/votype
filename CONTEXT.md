# Votype

Global voice typing for Linux: the user presses a hotkey, speaks, and the polished text is typed into the focused window. Votype only orchestrates: it sends each Recording to two ASR services at once, sends the Transcript to the Polishing endpoint, and types the result. When any of them fails, Votype reports the error; it does not retry, fall back to another service, or keep services alive. Two exceptions keep text flowing: when the secondary ASR service fails, Votype polishes the primary text alone; when Polish fails, Votype types the primary text. Both still report the error.

## Language

### Voice pipeline

**Recording**:
One audio capture, from the first hotkey press to the second.
_Avoid_: clip, session

**Piece**:
A part of a long Recording's audio, cut at a pause only because an ASR service cannot take the whole Recording at once. Pieces exist only for the ASR services: their texts are joined in order into one Transcript, and Polish always works on the whole Transcript.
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
Turning a Transcript into the final text with a single request to the Polishing endpoint; a long Recording is polished with one request per Piece.
_Avoid_: post-processing, PP, merge, fix

**Short Transcript**:
A Transcript whose primary text has fewer than 15 characters (but at least one letter or digit). Its primary text is typed without Polish (filler words removed). A primary text with no letter or digit counts as silence: nothing is typed, whatever the secondary says.
_Avoid_: short sentence, short text, quick path

**Polish off**:
The mode in which each Recording goes only to the Single ASR and its text, converted to Simplified Chinese and without Filler words, is typed without Polish. The Polishing model stays stored for when Polish is turned back on.
_Avoid_: raw mode, no-polish mode, bypass

**Single ASR**:
The one ASR service, chosen by the user from those configured, that serves Polish off. When it fails, nothing is typed.
_Avoid_: fallback ASR, default ASR

**Filler word**:
A sound such as 嗯, 呃 or um that carries no meaning. Removed from text typed without Polish (a Short Transcript, Polish off, the primary text after a Polish failure); Polish gets the ASR text as is and removes Filler words itself.
_Avoid_: disfluency, verbal tic

**Polishing model**:
The model name, chosen from those the Polishing endpoint offers, that performs Polish. Switchable from both the CLI and the settings dialog.
_Avoid_: post-processor, preset, LLM

**Polishing endpoint**:
The OpenAI-compatible base URL that serves Polishing models. An external dependency, not part of this project.
_Avoid_: proxy, tunnel, backend

**Phoneme service**:
An optional external service, reached by base URL, that turns a Recording into IPA phonemes (no tones, no word boundaries). When it is on, its phonemes go into the Polish request as evidence of pronunciation; when it is off or fails, Polish runs without them.
_Avoid_: ZIPA (the model it runs), phone recognizer, G2P

**Settings**:
Everything the user configures: the base URL and on/off state of each ASR service, the Polishing endpoint and the Phoneme service, the Polishing model and the API key file. Stored only in the settings database under the config root; the code holds no service addresses. A change is saved only after every service that is on passes its check; otherwise nothing is saved.
_Avoid_: config, preferences, defaults

**Setup**:
The first-run dialogue (`votype setup`) that fills empty Settings. The primary ASR service must pass its check or Setup fails; any other service may be left empty or, after a failed check, turned off at the user's choice.
_Avoid_: install wizard, onboarding

**Term list**:
Hand-maintained spellings of names and jargon given to every Polish request.
_Avoid_: vocab, glossary, hotwords

**Training data**:
The user's Recordings and the per-Recording log of Transcripts and final text, kept for future model training.
_Avoid_: logs, history

### Release lifecycle

**Package**:
The one file `votype.deb` that installs, upgrades and removes Votype with `sudo dpkg -i` (or `dpkg -r`). Everything it needs to stop the old daemon and start the new one is inside it and run by dpkg itself.
_Avoid_: installer, release

**Install script**:
Any file other than the Package (a `.sh`, `.py` or similar) that the user would run to install, upgrade or configure Votype. There must be none. Scripts inside the Package that dpkg runs on its own are part of the Package, not install scripts.
_Avoid_: deploy script, setup script

**Legacy version**:
Votype as it was before the 2026-10-02 rewrite. The rewrite changed only the implementation, so the Legacy version's behaviour is the reference: anything it did, Votype still does, unless the user decided otherwise.
_Avoid_: old code, v1

**Production**:
The installed package the user runs daily through the hotkey, together with its configuration and Training data.
_Avoid_: live, prod daemon, deployed copy

**Development**:
The source checkout and anything run from it. Never touches Production.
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
