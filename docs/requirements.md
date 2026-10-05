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
- How (to be reworked on fix/long-rework, 2026-10-05): the merged version cuts 60 s pieces and polishes
  each piece separately, which the user rejected.
- Proven by: `tests/thin/test_long_recordings.py` (sandbox, fake services that reject audio over 300 s
  like the real one) and `python3 -m tests.real.long_recordings` (real ASR services with the restored
  37 s / 187 s Recordings and about 5, 30 and 60 minutes of real Recordings, asserting complete text in
  order; part of the pre-release check). Status: **open** until fix/long-rework is merged.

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

Decided cases (2026-10-05, local/decisions-2026-10-05.md):
- The hotkey with no daemon running notifies, starts the daemon (the systemd user unit for the installed
  package) and says when it is ready or why it failed; a daemon that does not answer within 5 s is broken:
  it is reported, killed and started again the same way (4b).
- A missing or empty API key file is a Polish failure: the primary text is typed (5a).
- A damaged settings database: Votype refuses to record; the notification names the file and
  `votype setup` (6a).
- A config root that cannot be written: the text is still typed; the notification says the Recording, the
  Training data row or the log line was not saved, and why (7a).
- A recorder that exits during the Recording (microphone unplugged): what it recorded is typed, and the
  interruption is reported (8a; the Legacy version typed nothing).
- The secondary ASR service fails: the primary text alone is polished (9a).

- Decided by: the user, 2026-10-01 (ADR 0001) and 2026-10-02/05 (dead microphone, recorder crash, empty or
  cut-off Polish, newlines: keep Polish line breaks, bracketed paste in Kitty; the cases above).
- Proven by: `tests/thin/test_failure_reporting.py` (service failures incl. the secondary alone, Polish
  length guard, cut-off and empty output, unreadable API key file, unwritable errors.log),
  `test_no_signal.py` (dead microphone), `test_daemon.py` (recorder start failure and crash, interrupted
  Recording typed, empty Polish output, typing failure with the full text, empty or missing Recording,
  internal error, hung daemon, API key file, damaged settings database, unwritable config root),
  `test_daemon_start.py` (hotkey with no daemon, or a hung one that is replaced), `test_settings_cli.py` (damaged settings
  database), `test_paste_typing.py` (multi-line text into Kitty as one bracketed paste, into a GTK window
  with its line breaks). Status: **open** — not yet proven: a Polish output longer than 2048 bytes reaches
  Kitty as several pastes (bd voice_input-8x3, awaiting the user's decision); the desktop-level checks of
  the cases above are not yet in the pre-release check.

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
