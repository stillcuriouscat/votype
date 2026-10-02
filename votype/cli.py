"""Command line interface. Each feature adds its own subcommand via a `_add_<name>` function."""

import argparse
import sys
import wave
from pathlib import Path

from votype import config, pipeline
from votype.asr import AsrService
from votype.http_client import ServiceError
from votype.polish import PolishingSettings, default_system_prompt


def _add_transcribe(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("transcribe", help="run the pipeline on a WAV Recording and print the final text")
    parser.add_argument("recording", type=Path, help="WAV file")
    parser.add_argument("--primary-asr", default=config.DEFAULT_PRIMARY_ASR_URL, help="primary ASR service base URL")
    parser.add_argument("--secondary-asr", default=config.DEFAULT_SECONDARY_ASR_URL,
                        help="secondary ASR service base URL")
    parser.add_argument("--polishing-endpoint", default=config.DEFAULT_POLISHING_ENDPOINT,
                        help="Polishing endpoint base URL")
    parser.add_argument("--polishing-model", default=config.DEFAULT_POLISHING_MODEL)
    parser.add_argument("--api-key-file", type=Path, default=config.DEFAULT_API_KEY_FILE,
                        help="file holding the Polishing endpoint API key")
    parser.set_defaults(handler=_run_transcribe)


def _read_api_key(path: Path) -> str:
    key = path.expanduser().read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"API key file is empty: {path}")
    return key


def _run_transcribe(args: argparse.Namespace, config_root: config.ConfigRoot) -> int:
    settings = pipeline.PipelineSettings(
        primary=AsrService("primary ASR service", args.primary_asr, config.DEFAULT_PRIMARY_ASR_MODEL),
        secondary=AsrService("secondary ASR service", args.secondary_asr, config.DEFAULT_SECONDARY_ASR_MODEL),
        polishing=PolishingSettings(args.polishing_endpoint, args.polishing_model,
                                    _read_api_key(args.api_key_file)),
        system_prompt=default_system_prompt(),
    )
    result = pipeline.run(args.recording, settings, config_root)
    for failure in result.failures:
        print(f"votype: {failure.message}", file=sys.stderr)
    if not result.has_output:
        return 1
    print(result.final_text)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="votype", description="Global voice typing for Linux.")
    parser.add_argument("--root", type=Path, default=None,
                        help=f"config root (default: ${config.CONFIG_ROOT_ENV} or {config.DEVELOPMENT_CONFIG_ROOT})")
    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_transcribe(subparsers)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config_root = config.ConfigRoot(config.resolve_config_root(args.root))
    try:
        return args.handler(args, config_root)
    except (ServiceError, OSError, ValueError, wave.Error) as exc:
        print(f"votype: {exc}", file=sys.stderr)
    return 1
