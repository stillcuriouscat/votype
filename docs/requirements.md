# Votype requirements

What the user relies on. Each requirement names who decided it and when, and the test that proves it.
A requirement changes only by the user's decision; a test that proves one is never deleted or weakened
without the user's approval (see CLAUDE.md). Terms are defined in CONTEXT.md.

Status: **met** (a test proves it), **open** (not yet met or not yet proven).

## R1. Recordings up to one hour are typed in full

A Recording of any length up to 60 minutes is transcribed completely and its whole text is typed. A
service's own length limit is never a reason to drop or reject a Recording; Votype cuts long Recordings into
pieces at pauses, sends the pieces to the ASR services, and joins the texts in order.

- Waiting for the user's decision (current behaviour in brackets; each is one function in
  `votype/pipeline.py` and one constant in `tests/thin/test_long_recordings.py`):
  Q3, a piece fails in the primary ASR service [the other pieces' text is typed, plus one notification
  naming the failed pieces' time ranges: `_nothing_to_type`]; Q3b, a short piece (under 15 characters)
  inside a long Recording [typed as is, without Polish: `_short_piece_typed_as_is`].

- Decided by: the user, 2026-10-05 ("我们的需求是最长支持一小时的录音").
- History: 2026-03-14 a 37 s Recording came out as three characters and a 187 s one as one sentence; the
  fix cut audio into <= 30 s pieces at pauses (commit 8634d5d), with a regression test on real Recordings.
  The 2026-10-02 rewrite deleted that test, and the SenseVoice service kept its default 300 s limit, so
  Recordings over 5 minutes were rejected.
- How: pieces of at most 60 s, each cut at the quietest 300 ms in its last 20 s; 2 pieces in flight per
  ASR service, 4 Polish requests in flight, one Polish request per piece (measured 2026-10-05; see the
  commit messages of feat/long-recordings).
- Proven by: `tests/thin/test_long_recordings.py` (sandbox, fake services that reject audio over 300 s
  like the real one) and `python3 -m tests.real.long_recordings` (real ASR services with the restored
  37 s / 187 s Recordings and about 5, 30 and 60 minutes of real Recordings, asserting complete text in
  order; part of the pre-release check). Status: **met**, except the two decisions above.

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
