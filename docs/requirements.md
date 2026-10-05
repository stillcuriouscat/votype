# Votype requirements

What the user relies on. Each requirement names who decided it and when, and the test that proves it.
A requirement changes only by the user's decision; a test that proves one is never deleted or weakened
without the user's approval (see CLAUDE.md). Terms are defined in CONTEXT.md.

Status: **met** (a test proves it), **open** (not yet met or not yet proven).

## R1. Recordings up to one hour are typed in full

A Recording of any length up to 60 minutes is transcribed completely and its whole text is typed. A
service's own length limit is never a reason to drop or reject a Recording; Votype cuts long Recordings into
pieces at pauses, sends the pieces to the ASR services, and joins the texts in order.

- Only the audio is cut, and only as much as the ASR services need: each piece is as long as the services
  can take (SenseVoice rejects more than 300 s). Polish is one request for the whole joined Transcript, as
  in the old version (it cut only the ASR audio); its timeout grows with the text, while a Recording that
  needs no cutting keeps the normal Polish timeout (user, 2026-10-05: "ASR 切开来，不等于我们润色切开了。
  我们润色处理几万字轻轻松松"; Q3b, Q3c b).
- A piece whose ASR request fails is retried at least three times. If it still fails, the failure is
  reported (one notification naming the piece's time range) and the other pieces' text is still typed
  (user, 2026-10-05, Q3).

- Decided by: the user, 2026-10-05 ("我们的需求是最长支持一小时的录音").
- History: 2026-03-14 a 37 s Recording came out as three characters and a 187 s one as one sentence; the
  fix set SenseVoice's VAD to cut the audio into <= 30 s segments inside the ASR model, and the whole text
  was still polished in one request (commit 8634d5d), with a regression test on real Recordings.
  The 2026-10-02 rewrite deleted that test, and the SenseVoice service kept its default 300 s limit, so
  Recordings over 5 minutes were rejected.
- How (measured 2026-10-05, fix/long-rework): pieces of at most 290 s, each cut at the quietest 300 ms in
  its last 30 s; one piece in flight per ASR service, both services at once; an ASR request's timeout grows
  with its audio (30 s, or 0.3 s per second of audio when that is more: over 100 s); a failed piece
  request is retried 3 times (1, 2, 4 s apart); a silent piece adds no text; one Polish request for the whole Transcript with a
  timeout of 60 s + 30 ms per primary character (a Recording of one piece keeps the normal 30 s).
- Proven by: `tests/thin/test_long_recordings.py` (sandbox, fake services that reject audio over 300 s
  like the real one) and `python3 -m tests.real.long_recordings` (real ASR services with the restored
  37 s / 187 s Recordings and about 5, 30 and 60 minutes of real Recordings, asserting complete text in
  order, and with `--polish 60` one real Polish request for the whole 60 minute Transcript; part of the
  pre-release check). Status: **met** once fix/long-rework is merged.

## R2. A Short Transcript is typed at once, without Polish

With Polish on, a Recording whose primary text has fewer than 15 characters is typed as the primary text,
without Polish; a primary text with no letter or digit is silence and types nothing. Both ASR services still
run; the secondary text is only logged.

- Decided by: the user, 2026-10-04 (data on 547 real Recordings).
- Proven by: `tests/thin/test_short_transcript.py`. Status: **met**.

## R3. Nothing goes wrong silently

Every failure (a service down, Polish empty or cut off, a dead microphone, a recorder crash, typing failure)
is reported once by a notification and in errors.log, and the user gets the best text still available. A
line break never presses Enter: Polish output keeps its line breaks (paragraphs) and reaches Kitty as a
bracketed paste when the program in it enabled bracketed paste (shells, Claude Code), other windows through
the clipboard paste; ASR text typed without Polish is joined into one line.

- Decided by: the user, 2026-10-01 (ADR 0001) and 2026-10-02/05 (dead microphone, recorder crash, empty or
  cut-off Polish, newlines: keep Polish line breaks, bracketed paste in Kitty).
- Proven by: `tests/thin/test_failure_reporting.py` (service failures, Polish length guard, cut-off and empty
  output), `test_no_signal.py` (dead microphone), `test_daemon.py` (recorder start failure and crash, empty
  Polish output, typing failure with the full text, empty or missing Recording, internal error, hung daemon),
  `test_paste_typing.py` (multi-line text into Kitty as one bracketed paste, into a GTK window with its line
  breaks). Status: **open** — not yet proven: the hotkey pressed while the daemon is not running (awaiting
  the user's decision); a Polish output longer than 2048 bytes reaches Kitty as several pastes (bd
  voice_input-8x3, awaiting the user's decision).

## R4. Text reaches every kind of window

Dictation is typed into the focused window: Kitty, other terminals, browsers (Chrome) and other GUI
applications (Obsidian).

- Decided by: the user, 2026-10-02/03 (paste into Chrome and Obsidian failed).
- Proven by: `tests/thin/test_paste_typing.py` (GTK window, non-Kitty terminal, Kitty; special characters
  arrive as is), `test_desktop.py` (paste key chosen from the real WM_CLASS of GNOME Terminal, Konsole,
  Chrome, Firefox, Obsidian, VS Code); a real Chrome test is **open** (feat/deb-upgrade).

## R5. Install and upgrade with one command

`sudo dpkg -i votype.deb` installs or upgrades everything: it replaces the files, stops the old daemon and
starts the new one for logged-in users. The user's Settings and Training data survive every upgrade.

- Decided by: the user, 2026-10-03.
- Proven by: the pre-release check installing the current Production version, upgrading it with
  `sudo dpkg -i` while it runs, then running every desktop test. Status: **open** (feat/deb-upgrade).

## R6. Settings are explicit and checked

No service address is built into the code. Settings live in the settings database; `votype setup` fills
them on first use; the primary ASR service must pass its check, the other services may be left off. A
change is saved only when every service that is on passes its check. Settings are edited from a local web
page opened from the tray.

- Decided by: the user, 2026-10-05.
- Proven by: Chinese BDD scenarios for Setup and the settings page. Status: **open** (feat/settings-setup).

## R7. Pronunciation helps Polish (optional)

When the Phoneme service is on, its IPA phonemes go into the Polish request. It is off unless the user
sets it up; when it is off or fails, Polish runs without it.

- Decided by: the user, 2026-10-04/05 (A/B on 95 real Recordings: English-term recall 75% -> 79%).
- Proven by: open (feat/zipa-service, then Votype integration).
