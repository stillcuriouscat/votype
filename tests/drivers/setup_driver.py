"""Drive the real interactive `votype setup` through a pseudo-terminal, as a user types.

pexpect gives the child a real pty, so `input()` uses readline exactly as in a terminal:
the pre-filled value is there, Enter accepts it, Ctrl-U clears the line. Bracketed paste
is turned off through INPUTRC so readline's escape codes never hide a prompt.

Answers are given per prompt, in order. A prompt with no answer left stops the dialogue
with Ctrl-C (Setup then saves nothing) and the driver fails, so it never guesses.

    python3 -m tests.drivers.setup_driver --root ROOT --answer primary-asr=@enter \\
        --answer secondary-asr=@enter --answer polishing-endpoint=@enter --answer api-key-file=@enter \\
        --answer polishing-model=gpt-5.6-terra --answer phoneme-service=@clear

Prompts: primary-asr, secondary-asr, polishing-endpoint, api-key-file, polishing-model,
phoneme-service, single-asr, retry-or-abort, turn-off-secondary-asr, turn-off-polishing-endpoint,
turn-off-phoneme-service. Values: @enter (accept what is pre-filled), @clear (empty answer),
@ctrl-c (interrupt), or any text (replaces what is pre-filled).
"""

import argparse
import os
import re
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import pexpect

from tests import votype_cmd

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS = {
    "primary-asr": r"Primary ASR service URL: ",
    "secondary-asr": r"Secondary ASR service URL \(empty = off\): ",
    "polishing-endpoint": r"Polishing endpoint URL \(empty = off\): ",
    "api-key-file": r"API key file: ",
    "polishing-model": r"Polishing model \(number or name\): ",
    "phoneme-service": r"Phoneme service URL \(empty = off\): ",
    "single-asr": r"Single ASR \(1 or 2\): ",
    "retry-or-abort": r"Retry or abort\? \[r/a\]: ",
    "turn-off-secondary-asr": r"Turn the secondary ASR service off\? \[y/n\]: ",
    "turn-off-polishing-endpoint": r"Turn the Polishing endpoint off\? \[y/n\]: ",
    "turn-off-phoneme-service": r"Turn the Phoneme service off\? \[y/n\]: ",
}
ENTER, CLEAR, CTRL_C = "@enter", "@clear", "@ctrl-c"
KILL_LINE = "\x15"  # Ctrl-U: readline discards the pre-filled text
INPUTRC = "set enable-bracketed-paste off\nset horizontal-scroll-mode on\n"
DEFAULT_TIMEOUT_S = 90.0
PREFILL_SETTLE_S = 0.3


class NoAnswer(AssertionError):
    """`votype setup` asked something the answers do not cover."""


@dataclass
class Result:
    exit_code: int | None
    transcript: str
    asked: list[str] = field(default_factory=list)  # prompt ids, in the order they appeared
    prefilled: dict[str, list[str]] = field(default_factory=dict)  # prompt id -> what was pre-filled


def votype_command(root: Path | None, votype: list[str] | None = None) -> list[str]:
    """`VOTYPE [--root ROOT] setup`; VOTYPE is `votype` or else the votype under test (tests/votype_cmd.py)."""
    argv = list(votype) if votype else votype_cmd.votype_argv()
    if root is not None:
        argv += ["--root", str(root)]
    return argv + ["setup"]


def _keys_for(answer: str) -> str:
    if answer == ENTER:
        return "\r"
    if answer == CLEAR:
        return KILL_LINE + "\r"
    return KILL_LINE + answer + "\r"


def _prefill(child: pexpect.spawn) -> str:
    """The text readline pre-filled after the prompt: everything it prints before waiting for keys."""
    text, child.buffer = child.buffer, ""  # what arrived together with the prompt
    while True:
        try:
            text += child.read_nonblocking(4096, timeout=PREFILL_SETTLE_S)
        except (pexpect.TIMEOUT, pexpect.EOF):
            return text


def drive(argv: list[str], answers: Iterable[tuple[str, str]], env: dict[str, str] | None = None,
          cwd: Path = REPO_ROOT, timeout: float = DEFAULT_TIMEOUT_S, echo_to=None) -> Result:
    """Run `argv` (a `votype ... setup` command) in a pty and answer each prompt from `answers`."""
    queues: dict[str, list[str]] = {}
    for prompt_id, answer in answers:
        if prompt_id not in PROMPTS:
            raise ValueError(f"unknown prompt {prompt_id!r}; known: {', '.join(PROMPTS)}")
        queues.setdefault(prompt_id, []).append(answer)
    with tempfile.TemporaryDirectory(prefix="votype-setup-driver-") as scratch:
        inputrc = Path(scratch) / "inputrc"
        inputrc.write_text(INPUTRC)
        child_env = {**votype_cmd.child_env({**os.environ, **(env or {})}),
                     "INPUTRC": str(inputrc), "TERM": "dumb", "COLUMNS": "200"}
        child = pexpect.spawn(argv[0], argv[1:], env=child_env, cwd=str(cwd), encoding="utf-8",
                              codec_errors="replace", timeout=timeout, dimensions=(40, 200))
        if echo_to is not None:
            child.logfile_read = echo_to
        transcript: list[str] = []
        result = Result(exit_code=None, transcript="")
        ids = list(PROMPTS)
        patterns = [re.compile(PROMPTS[prompt_id]) for prompt_id in ids] + [pexpect.EOF]
        try:
            while True:
                index = child.expect(patterns)
                transcript.append(child.before + (child.after if isinstance(child.after, str) else ""))
                if index == len(ids):
                    break
                prompt_id = ids[index]
                result.asked.append(prompt_id)
                prefilled = _prefill(child)
                transcript.append(prefilled)
                result.prefilled.setdefault(prompt_id, []).append(prefilled)
                if not queues.get(prompt_id):
                    child.sendintr()
                    child.expect(pexpect.EOF)
                    transcript.append(child.before)
                    raise NoAnswer(f"no answer left for the prompt {prompt_id!r}")
                answer = queues[prompt_id].pop(0)
                if answer == CTRL_C:
                    child.sendintr()
                else:
                    child.send(_keys_for(answer))
        finally:
            child.close()
            result.exit_code = child.exitstatus
            result.transcript = "".join(transcript)
    return result


def _parse_answer(text: str) -> tuple[str, str]:
    prompt_id, sep, answer = text.partition("=")
    if not sep:
        raise argparse.ArgumentTypeError(f"expected PROMPT=VALUE, got {text!r}")
    return prompt_id, answer


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, help="config root passed to votype (default: votype's own)")
    parser.add_argument("--votype", nargs="+", metavar="ARG",
                        help="the votype command (default: $VOTYPE_CMD, else this checkout, `python3 -m votype`; "
                             "the installed package: /usr/bin/votype)")
    parser.add_argument("--answer", type=_parse_answer, action="append", default=[], metavar="PROMPT=VALUE")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="seconds to wait per prompt")
    args = parser.parse_args()
    try:
        result = drive(votype_command(args.root, args.votype), args.answer, timeout=args.timeout,
                       echo_to=sys.stdout)
    except NoAnswer as exc:
        print(f"\nsetup_driver: {exc}; interrupted, so nothing was saved", file=sys.stderr)
        return 2
    print(f"\nsetup_driver: votype setup exited with {result.exit_code}; asked: {', '.join(result.asked)}")
    return 0 if result.exit_code == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
