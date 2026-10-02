# Votype

Global voice typing for Linux. Press a hotkey, speak, press it again, and the polished text is typed into the focused window.

Votype is a thin orchestrator. It holds no speech model of its own:

1. It records with `pw-record`.
2. It sends the Recording to two ASR services at once (or, with Polish off, to one chosen ASR service and types its text directly): a primary (Chinese-strong) and a secondary (English-strong).
3. It sends both texts to an OpenAI-compatible Polishing endpoint in one request, together with a hand-maintained Term list.
4. It types the result into the focused window (clipboard paste via `xdotool`, `Ctrl+Shift+V` in terminals).

When a service fails, Votype reports the error (desktop notification and `errors.log`). It does not retry, fall back to other services, or keep services alive. Two exceptions keep text flowing: if the secondary ASR fails, the primary text is polished alone; if Polish fails, the primary text is typed. See [CONTEXT.md](CONTEXT.md) for the vocabulary and [docs/adr/0001](docs/adr/0001-asr-as-external-services.md) for why ASR lives outside this project.

## Requirements

- Linux with an X11 session (Wayland is not supported: typing uses `xdotool`)
- Python 3.12 with PyGObject, GTK 3 and Ayatana AppIndicator for the tray and settings dialog
- `pw-record` (PipeWire), `xdotool`, `xclip`, `notify-send`

On Ubuntu 24.04:

```bash
sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 \
    pipewire-bin xdotool xclip libnotify-bin libopencc1.1 libopencc-data
```

The code uses only the Python standard library plus `gi`. There is no `pip install` step.

## External services

Votype expects three HTTP services. Running them is their own job (for example as systemd user services); Votype only calls them.

| Service | Default base URL | Request Votype sends |
|---|---|---|
| Primary ASR (SenseVoice) | `http://127.0.0.1:8040/v1` | `POST /audio/transcriptions`, model `sensevoice-small` |
| Secondary ASR (Whisper) | `http://127.0.0.1:8050/v1` | `POST /audio/transcriptions`, model `small` |
| Polishing endpoint | `http://127.0.0.1:8317/v1` | `POST /chat/completions`, `GET /models` |

**ASR contract** (OpenAI-compatible): `multipart/form-data` with `file` (16 kHz, 16-bit mono WAV), `model` and `response_format=json`; the reply is JSON with a `text` field. Any server that implements this works, such as FunASR's server for SenseVoice and whisper.cpp's server for Whisper.

**Polishing contract** (OpenAI-compatible chat completions): a system prompt (merge instructions plus the Term list) and one user message holding `Chinese ASR: ...` and, when available, `English ASR: ...`. The API key is read from a file (default `~/.config/cli-proxy-api/client_api_key`, override with `--api-key-file`) and sent as a Bearer token. A reply more than twice as long as the primary text is rejected (length guard).

The URLs and the Polishing model are user settings (see below).

**Polish off**: each Recording goes only to the Single ASR (`single-asr`, chosen in the CLI or the dialog, where the Polishing model is greyed out meanwhile). Its text is converted to Simplified Chinese with OpenCC (`libopencc1.1`, `libopencc-data`, through ctypes) and typed; if that service fails, nothing is typed. The ASR list comes from each service's `GET /models` (a service without it, like whisper.cpp, is listed by its address). Training data rows record `polish`, `asr_service` and `asr_model`.

## Usage

Run from the source checkout with `python -m votype`:

```bash
python -m votype daemon            # tray icon + daemon (one per config root); --no-tray for headless
python -m votype toggle            # start a Recording, or stop it and type the text
python -m votype status            # config root, channel, daemon state, Polishing model

python -m votype transcribe recording.wav    # run the pipeline on a WAV file and print the text
python -m votype settings show
python -m votype settings set polishing-model <model>   # checked against the endpoint's /models
python -m votype settings set primary-asr http://127.0.0.1:8040/v1
python -m votype settings models   # list the models the Polishing endpoint offers
python -m votype settings dialog   # the tray's "Settings..." dialog
python -m votype settings set polish off              # Polish off: one ASR service, no Polishing endpoint
python -m votype settings set single-asr secondary-asr
python -m votype settings asr      # list the ASR services by the model they report (* = Single ASR)
```

Bind a desktop hotkey to the `toggle` command (for example in GNOME: Settings, Keyboard, Custom Shortcuts). Setting keys are `primary-asr`, `secondary-asr`, `polishing-endpoint`, `polishing-model`, `polish` (`on`/`off`) and `single-asr`; changes apply to the next Recording without restarting the daemon.

### Config root

Everything Votype writes lives under one config root: `settings.db`, `errors.log`, and the Training data (`recording_YYYYMMDD_HHMMSS.wav` files, kept until they exceed 10 GiB in total, and one row per Recording in `transcriptions.csv`).

The root is `--root DIR`, else `$VOTYPE_ROOT`, else the channel's default:

| Channel | What runs | Default root |
|---|---|---|
| `production` | the installed package (code under `/usr/share/votype`) | `~/.config/voice-input` |
| `development` | the source checkout, or an extracted Candidate | `~/.config/votype-dev` |

A development run refuses to start when its root is the Production root (or inside it), even when given explicitly. Daemons on different roots use different sockets and can run side by side. The first line of `votype status` shows `root=... channel=... socket=...`.

## Packaging

Votype ships as one `Architecture: all` .deb with no bundled Python libraries: everything it needs comes from Ubuntu (`Depends:` in `packaging/control.in`). It installs `/usr/bin/votype`, the package under `/usr/share/votype/`, and a systemd user unit `votype.service` that is not enabled automatically. Installing, upgrading or removing it never touches `~/.config/voice-input`.

```bash
scripts/build-deb.sh                          # -> dist/votype_<version>_all.deb (needs a clean checkout)
scripts/run-candidate.sh dist/votype_<version>_all.deb status   # run it without installing
scripts/verify-deb-lifecycle.sh               # install/upgrade/downgrade/remove in a clean ubuntu:24.04 container
```

The version lives in `votype/__init__.py`; a build appends `~git<commit time>.<short sha>`. `run-candidate.sh` extracts the .deb into `~/.cache/votype-candidate/<version>/root` and runs it with `--root ~/.cache/votype-candidate/<version>/config`.

Deploy (installing a Candidate as Production) is done by hand:

```bash
sudo apt install ./dist/votype_<version>_all.deb
systemctl --user enable --now votype
gsettings set org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/ command '/usr/bin/votype toggle'
sudo apt install --allow-downgrades ./votype_<older version>_all.deb   # roll back, then: systemctl --user restart votype
```

## Development

```
votype/              the package (CLI, daemon, tray, pipeline, service clients)
votype/resources/    Polish system prompt, Term list, tray icons
tests/thin/          test suite (fake HTTP services, fake recorder)
docker-sandbox/      isolated test runner
packaging/           .deb control template, launcher, systemd user unit
scripts/             .deb build, Candidate runner, git hook installer
```

Run the tests in the Docker sandbox (non-root, read-only source mount, no network, no host home):

```bash
docker-sandbox/run-tests.sh                 # whole suite
docker-sandbox/run-tests.sh -k settings     # extra arguments go to pytest
scripts/install-git-hooks.sh                # run the suite before every git push
```

Edit the Polish prompt in `votype/resources/polish-system.txt` and the Term list in `votype/resources/terms.txt`.

## License

MIT
