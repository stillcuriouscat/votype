# Votype

Global voice typing for Linux. Press a hotkey, speak, press it again, and the polished text is typed into the focused window.

Votype is a thin orchestrator. It holds no speech model of its own:

1. It records with `pw-record` (or `arecord` when PipeWire is not installed).
2. It sends the Recording to two ASR services at once (or, with Polish off, to one chosen ASR service and types its text directly): a primary (Chinese-strong) and a secondary (English-strong).
3. It sends both texts to an OpenAI-compatible Polishing endpoint in one request, together with a hand-maintained Term list.
4. It types the result into the focused window (clipboard paste via `xdotool`, `Ctrl+Shift+V` in terminals).

When a service fails, Votype reports the error (desktop notification and `errors.log`). It does not retry, fall back to other services, or keep services alive. Two exceptions keep text flowing: if the secondary ASR fails, the primary text is polished alone; if Polish fails, the primary text is typed. See [GLOSSARY.md](GLOSSARY.md) for the vocabulary and [docs/adr/0001](docs/adr/0001-asr-as-external-services.md) for why ASR lives outside this project.

## Requirements

- Linux with an X11 session (Wayland is not supported: typing uses `xdotool`)
- Python 3.12 with PyGObject, GTK 3 and Ayatana AppIndicator for the tray; a web browser for the settings page
- `pw-record` (PipeWire) or `arecord` (ALSA), `xdotool`, `xclip`, `notify-send`

All of them are Ubuntu packages named in the Package's `Depends:` (`packaging/control.in`); `sudo dpkg -i` (see [Install and upgrade](#install-and-upgrade)) is the only install step, and it names any that is missing. The code uses only the Python standard library plus `gi`, so there is no `pip install` step and no install script.

## External services

Votype calls up to four HTTP services. Running them is their own job (for example as systemd user services); Votype only calls them. Votype holds no address of its own: `votype setup` asks for each one (the suggestions below are pre-filled) and stores it in `settings.db`.

| Service | Suggested base URL | Request Votype sends |
|---|---|---|
| Primary ASR (SenseVoice), always on | `http://127.0.0.1:8040/v1` | `POST /audio/transcriptions`, model `sensevoice-small` |
| Secondary ASR (Whisper), optional | `http://127.0.0.1:8050/v1` | `POST /audio/transcriptions`, model `small` |
| Polishing endpoint, optional | `http://127.0.0.1:8317/v1` | `POST /chat/completions`, `GET /models` |
| Phoneme service (ZIPA), optional | `http://127.0.0.1:8060/v1` | `POST /audio/transcriptions` |

**ASR contract** (OpenAI-compatible): `multipart/form-data` with `file` (16 kHz, 16-bit mono WAV), `model` and `response_format=json`; the reply is JSON with a `text` field. Any server that implements this works, such as FunASR's server for SenseVoice and whisper.cpp's server for Whisper.

**Polishing contract** (OpenAI-compatible chat completions): a system prompt (merge instructions plus the Term list) and one user message holding `Chinese ASR: ...` and, when available, `English ASR: ...`. The API key is read from a file (its path is a setting, `api-key-file`; the key itself is never stored; `--api-key-file` overrides the path for one command) and sent as a Bearer token. An empty reply, or one more than twice as long as the primary text (length guard), is a Polish failure. Line breaks in the reply are kept: Kitty receives the text as a bracketed paste when the program in it enabled bracketed paste (shells, Claude Code), and other windows receive it through the clipboard, so a line break is never pressed as Enter there.

**Checks**: every change to the settings (Setup, `votype settings set`, the settings page) first checks each service that is on, with one real request: an ASR or Phoneme service gets a bundled 1 s silent 16 kHz WAV and must answer JSON with `text`; for the Polishing endpoint the key file must be readable and `GET /models` must list the chosen model (no generation request). If any check fails, nothing is saved and the error names the service.

**Short Transcript**: with Polish on, a primary text of fewer than 15 characters (Chinese characters, letters, digits, punctuation and spaces count 1 each) is typed without a Polish request; the secondary text is still recorded but not used. A primary text with no letter or digit (empty, or only `.` / `。`) is silence: nothing is typed, whatever the secondary says. Training data rows record `polish` = `short`.

**Filler words** (嗯, 啊, 那个 ...) are removed only by Polish. No code removes them, so text typed without Polish (a Short Transcript, Polish off, the primary text after a Polish failure) is the ASR text as returned, and the 15 characters are counted on it.

**Polish off**: each Recording goes only to the Single ASR (`single-asr`, chosen in the CLI or on the settings page, where the Polishing model is greyed out meanwhile). Its text is converted to Simplified Chinese with OpenCC (`libopencc1.1`, `libopencc-data`, through ctypes) and typed; if that service fails, nothing is typed. The ASR list comes from each service's `GET /models` (a service without it, like whisper.cpp, is listed by its address). Training data rows record `polish`, `asr_service` and `asr_model`.

## Usage

Run from the source checkout with `python -m votype`:

```bash
python -m votype setup             # first run: asks for each service, checks it, saves at the end
python -m votype daemon            # tray icon + daemon (one per config root); --no-tray for headless
python -m votype toggle            # start a Recording, or stop it and type the text
python -m votype start             # start a Recording (refused while one runs)
python -m votype stop              # stop the Recording and type the text
python -m votype kill              # stop the daemon (systemd's: stops votype.service first)
python -m votype status            # config root, daemon state, Polishing model

python -m votype transcribe recording.wav    # run the pipeline on a WAV file and print the text
python -m votype settings show
python -m votype settings set polishing-model <model>   # every service that is on is checked first
python -m votype settings set primary-asr http://127.0.0.1:8040/v1
python -m votype settings set secondary-asr-state off  # turn an optional service off (the URL is kept)
python -m votype settings models   # list the models the Polishing endpoint offers
python -m votype settings page     # address of the daemon's settings page (the tray's "Settings...")
python -m votype settings set polish off              # Polish off: one ASR service, no Polishing endpoint
python -m votype settings set single-asr secondary-asr
python -m votype settings set polish-timeout-s 45      # seconds; "" = back to the default
python -m votype settings asr      # list the ASR services by the model they report (* = Single ASR)
```

The daemon binds Super+R to `/usr/bin/votype toggle` itself on every start (see [Install and upgrade](#install-and-upgrade)), wherever its code lives. Until Setup has stored the primary ASR service, the daemon still runs but the hotkey only shows the notification "Votype is not set up: run `votype setup` first." and records nothing.

Setting keys are `primary-asr`, `secondary-asr`, `secondary-asr-state`, `polishing-endpoint`, `polish` (the Polishing endpoint's `on`/`off`), `polishing-model`, `api-key-file`, `phoneme-service`, `phoneme-service-state`, `single-asr` and the timeouts in seconds `asr-timeout-s` (default 30), `asr-timeout-s-per-audio-s` (0.3), `polish-timeout-s` (30), `long-polish-base-s` (60) and `long-polish-s-per-char` (0.03); changes apply to the next Recording without restarting the daemon. A timeout with no row has its default (`settings show` lists only stored timeouts; `settings set <timeout> ""` removes one); Setup does not ask about them.

**Settings page**: the daemon serves a page on `127.0.0.1` at a random port; the tray's "Settings..." opens it in the default browser. It shows and edits exactly what `settings.db` holds; Save runs the checks above, and only Save saves. Every request needs the random token in the page address (and the API also needs it in a header), and the Host header must name the page, so other websites cannot read or change the settings.

### Config root

Everything Votype writes lives under one config root: `settings.db`, `errors.log`, and the Training data (`recording_YYYYMMDD_HHMMSS.wav` files, kept until they exceed 10 GiB in total, and one row per Recording in `transcriptions.csv`, including how many seconds the primary ASR, the secondary ASR, Polish and typing took: `primary_asr_s`, `secondary_asr_s`, `polish_s`, `typing_s`, empty for a step that did not run).

The root is `--root DIR`, else `$VOTYPE_ROOT`, else `~/.config/voice-input`. Votype runs the same way wherever its code lives (installed, an extracted Candidate, or the source checkout), so a source run without `--root` uses the installed package's root; the tests isolate themselves (Docker sandbox, gate container, or a root of their own). Daemons on different roots use different sockets and can run side by side. The first line of `votype status` shows `root=... socket=...`.

systemd runs the daemon of the default root (`votype.service`). With no daemon running, the hotkey starts it through the unit when the root is the default root and the unit is installed (`systemctl --user cat votype.service`), and runs `votype --root ROOT daemon` otherwise. `votype kill` and the replacement of a hung daemon go through the unit when the daemon's process is in `votype.service`'s cgroup; the daemon's status reply says so (`systemd_managed`).

## Packaging

Votype ships as one `Architecture: all` .deb with no bundled Python libraries: everything it needs comes from Ubuntu (`Depends:` in `packaging/control.in`). It installs `/usr/bin/votype`, the package under `/usr/share/votype/`, a man page, and a systemd user unit `votype.service`. Installing, upgrading or removing it never touches `~/.config/voice-input`.

```bash
scripts/build-deb.sh                          # -> dist/votype_<version>_all.deb (needs a clean checkout)
scripts/run-candidate.sh dist/votype_<version>_all.deb status   # run it without installing
scripts/verify-deb-lifecycle.sh               # install/upgrade/downgrade/remove, and an install without PipeWire, in a clean ubuntu:24.04 container
```

The version lives in `votype/__init__.py`; a build appends `~git<commit time>.<short sha>`. `run-candidate.sh` extracts the .deb into `~/.cache/votype-candidate/<version>/root` and runs it with `--root ~/.cache/votype-candidate/<version>/config`. First it checks the .deb's `Depends:` against the installed packages as `dpkg -i` would (alternatives and versions, with `dpkg-checkbuilddeps` from `dpkg-dev`).

### Install and upgrade

The only install and upgrade command is:

```bash
sudo dpkg -i votype_<version>_all.deb
```

The package's maintainer scripts are debhelper's own code for systemd user units (`packaging/postinst`, `prerm`, `postrm`, copied from `dh_installsystemduser`):

- install: enables `votype.service` for every user and starts it in every running user session;
- upgrade: reloads every running user manager and restarts the running daemons, so they run the new code;
- `dpkg -r`: stops the daemons; `dpkg -P`: also removes the enable links.

A user manager that cannot be reached never fails the package. On start, the daemon binds Super+R to `/usr/bin/votype toggle` (a GNOME custom keybinding) only if the user has no keybinding for votype yet and Super+R is free; it never changes an existing binding. `votype status` shows the version the running daemon loaded and flags a daemon that still runs older code.

### Pre-release check

Before a .deb is installed, `scripts/pre-release-check` runs exactly that install on a whole desktop machine in a container:

```bash
scripts/pre-release-check dist/votype_<version>_all.deb   # last line: the sudo dpkg -i command to run
```

It refuses a checkout with uncommitted changes in `votype/ packaging/ scripts/ tests/` or a .deb built from other packaged sources. Then:

1. the sandbox tests;
2. the real-service checks on this host (`tests/real/`): the ASR service contract, long Recordings, the Polish contract, and the Phoneme service with Polish (R7: the Recording's IPA is the last line of the Polish request);
3. the install test (`tests/gate/desktop_gate.py`) in the gate container: the current Production .deb (`VOTYPE_PRODUCTION_DEB`, default: the release of the version installed on this host) is installed with `sudo dpkg -i`, enabled and running, with the user's Super+R binding; `sudo dpkg -i` of the Candidate must replace the running daemon with one that reports the Candidate's version and keep the hotkey; lintian must report no errors or warnings; then the whole desktop series runs on the installed system, followed by `dpkg -r`, `dpkg -P` and a fresh install that must enable and start the daemon and bind Super+R;
4. the .deb lifecycle in a clean container (`scripts/verify-deb-lifecycle.sh`);
5. on success a pass stamp `~/.local/share/votype-releases/gate/<sha256>.ok`, the .deb copied to `~/.local/share/votype-releases/`, and the install command printed.

Logs, screenshots and Midscene reports go to `~/.local/share/votype-releases/gate/logs/`.

The gate image uses `https://registry.npmmirror.com` for both the npm installation of Bun and Bun's locked GUI dependencies. Manual `docker build` commands can override both installers with `--build-arg NPM_REGISTRY=URL`. The host's npm configuration is unchanged.

**Gate container** (`tests/gate/`): Ubuntu 24.04 with systemd as PID 1, Xvfb + `gnome-shell --x11` + the ubuntu-appindicators extension + `gsd-media-keys`, Kitty, Google Chrome and Midscene. The desktop series checks:

- the packaged unit, status (`root=~/.config/voice-input`, the daemon reports that systemd runs it) and restart;
- the tray icon and its Settings... item;
- Super+R pressed on the virtual display, which records one real Recording (the fixture is played through the speakers and heard by the microphone) and types its text into Kitty, where it must match the fixture's reference text (character error rate at most 0.5; `VOTYPE_GATE_FIXTURE`, `VOTYPE_GATE_REPLAY`);
- `votype setup` driven through a pty (`tests/drivers/setup_driver.py`) before the hotkey checks;
- the settings page flow (`tests/gui/settings-page.test.mjs`);
- a GNOME notification when the primary ASR URL points to an unused port; a dead microphone and a recorder that dies;
- paste into a GTK window and into Google Chrome.

Each run makes 1 Polish call and at most 40 Midscene vision calls, and stops at the first 429 or `usage_limit_reached`.

The container shares only what `scripts/pre-release-check` lists in one comment:

- the host's PulseAudio-protocol and PipeWire sockets. The fixture plays as its own `paplay` stream, named `votype-gate-smoke`. The default speaker is set to 100% and unmuted only while the fixture plays, then its exact volume and mute are restored (also on failure); this is the only host volume change. No audio server runs in the container, so the microphone is open only during a Recording.
- `127.0.0.1:8040/8050/8317`, through a socat sidecar. The gate container itself has `--network none`, because `--network host` would also share the host's abstract Unix sockets (X11, D-Bus).
- read-only: the Candidate and Production .debs, `tests/` and the fixture. The API key file is copied through stdin into a 0600 file of the container's desktop user, who has a uid of its own (61003), so the host user's per-uid kernel limits (inotify instances) do not apply to it.

Everything else is the container's own: `/tmp`, `/run`, home, D-Bus, dconf, at-spi, the display and systemd. The container is limited to 2 CPUs, 4 GB of memory and 512 tasks. systemd needs a writable cgroup, so the container gets a private cgroup namespace and `SYS_ADMIN` (with AppArmor unconfined) to remount it read-write.

## Development

```
votype/              the package (CLI, daemon, tray, pipeline, service clients)
votype/resources/    Polish system prompt, Term list, tray icons, settings page, the checks' silent WAV
tests/thin/          test suite: votype runs as a process, only the HTTP services are fakes
tests/systemd/       tests against a real systemd user manager (votype.service) and a second real user
tests/features/      Chinese Gherkin scenarios (pytest-bdd): Setup, settings page (headless Chromium), CLI, daemon
tests/drivers/       setup_driver.py: drives the real `votype setup` through a pty (pexpect)
tests/gui/           Midscene GUI checks (settings page, tray, notification)
tests/gate/          pre-release check container (Dockerfile, session units, in-container install test)
docker-sandbox/      isolated test runner
packaging/           .deb control template, maintainer scripts, launcher, man page, systemd user unit
scripts/             .deb build, Candidate runner, pre-release check, git hook installer
```

Run the tests in the Docker sandbox, a container with systemd as PID 1 (tests as a non-root user, read-only source mount, no network, no host home):

```bash
docker-sandbox/run-tests.sh                 # whole suite, on 8 pytest-xdist workers
docker-sandbox/run-tests.sh -k settings     # extra arguments go to pytest
VOTYPE_TEST_WORKERS=0 docker-sandbox/run-tests.sh   # one process, tests in order (debugging)
scripts/install-git-hooks.sh                # run the suite before every git push
```

Edit the Polish prompt in `votype/resources/polish-system.txt` and the Term list in `votype/resources/terms.txt`.

With the Phoneme service on, the Recording also goes to it (at the same time as to the ASR services, piece by piece for a long Recording), the Polish request gets a last user-message line `Phonemes (IPA): ...`, and the note in `votype/resources/polish-phonemes.txt` is appended to the Polish prompt. When the Phoneme service is off, fails or hears nothing, Polish runs without phonemes (a failure is reported once).

## License

MIT
