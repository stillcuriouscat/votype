"""The voice pipeline: Recording -> both ASR services in parallel -> Polish -> final text.

Service URLs and models arrive as parameters; this module never decides where they come from.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from votype import config, training_data
from votype.asr import AsrService, transcribe
from votype.audio import trim_leading_clipping
from votype.config import ConfigRoot
from votype.polish import PolishingSettings, Transcript, default_system_prompt, polish
from votype.settings import Settings


@dataclass(frozen=True)
class PipelineSettings:
    primary: AsrService
    secondary: AsrService
    polishing: PolishingSettings
    system_prompt: str


def settings_from(user_settings: Settings, api_key: str) -> PipelineSettings:
    """Pipeline settings for one Recording from the user settings (load them fresh per Recording)."""
    return PipelineSettings(
        primary=AsrService("primary ASR service", user_settings.primary_asr, config.DEFAULT_PRIMARY_ASR_MODEL),
        secondary=AsrService("secondary ASR service", user_settings.secondary_asr,
                             config.DEFAULT_SECONDARY_ASR_MODEL),
        polishing=PolishingSettings(user_settings.polishing_endpoint, user_settings.polishing_model, api_key),
        system_prompt=default_system_prompt(),
    )


@dataclass(frozen=True)
class PipelineResult:
    transcript: Transcript
    final_text: str


def transcribe_both(primary: AsrService, secondary: AsrService, wav_bytes: bytes) -> Transcript:
    """Send the Recording to both ASR services at once."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        primary_future = pool.submit(transcribe, primary, wav_bytes)
        secondary_future = pool.submit(transcribe, secondary, wav_bytes)
        return Transcript(primary=primary_future.result(), secondary=secondary_future.result())


def run(recording: Path, settings: PipelineSettings, config_root: ConfigRoot) -> PipelineResult:
    """Run the whole pipeline once and append the Training data row."""
    recording = recording.resolve()
    wav_bytes = trim_leading_clipping(recording)
    transcript = transcribe_both(settings.primary, settings.secondary, wav_bytes)
    final_text = polish(settings.polishing, settings.system_prompt, transcript)
    training_data.append_row(
        config_root.training_csv, recording, transcript.primary, transcript.secondary,
        final_text, settings.polishing.model,
    )
    return PipelineResult(transcript=transcript, final_text=final_text)
