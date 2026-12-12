"""Settings, read once at the start: config.toml, credentials.toml, options and environment."""

import os
import shutil
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
CONFIG_NAME = "config.toml"
CREDENTIALS_NAME = "credentials.toml"


class ConfigError(Exception):
    """A setting is wrong. The message says which one and in which file."""


@dataclass(frozen=True)
class Credentials:
    """A Spotify Web API app (developer.spotify.com), used to look up all artists."""

    client_id: str
    client_secret: str


@dataclass(frozen=True)
class Config:
    """Everything the program needs to know."""

    project_dir: Path
    captures_dir: Path               # songs being recorded (WAV)
    output_dir: Path                 # finished songs (FLAC)
    ffmpeg: str | None               # None: songs stay WAV files
    credentials: Credentials | None  # None: only what the Spotify app reports
    target: str = "spotify"          # the PipeWire node that pw-record records
    force_volume: bool = False
    reroute: bool = False            # ask at the start which output Spotify plays through


def load_config(
    *,
    force_volume: bool = False,
    reroute: bool = False,
    project_dir: Path = PROJECT_DIR,
    environ: Mapping[str, str] = os.environ,
) -> Config:
    """Read the settings; raises ConfigError with a readable message if one is wrong."""
    config_file = project_dir / CONFIG_NAME
    settings = _read_toml(config_file, allowed={"output_dir"})
    output = settings.get("output_dir", "captures")
    if not isinstance(output, str) or not output.strip():
        raise ConfigError(
            f'{config_file}: output_dir must be a folder in quotes, like  output_dir = "~/Music/Spotify"'
        )
    bundled = project_dir / "bin" / "ffmpeg"
    return Config(
        project_dir=project_dir,
        captures_dir=project_dir / "captures",
        # "~" is the home folder; a relative path is inside the project folder
        output_dir=(project_dir / Path(output.strip()).expanduser()).resolve(),
        ffmpeg=str(bundled) if os.access(bundled, os.X_OK) else shutil.which("ffmpeg"),
        credentials=_read_credentials(project_dir / CREDENTIALS_NAME),
        target=environ.get("SPOTIFY_CAPTURE_TARGET", "spotify"),
        force_volume=force_volume,
        reroute=reroute or environ.get("SPOTIFY_CAPTURE_REROUTE") == "1",
    )


def _read_toml(path: Path, allowed: set[str]) -> dict[str, object]:
    """The settings in a TOML file; {} if there is no such file."""
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from e
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(
            f"{path}: unknown setting {', '.join(unknown)} (known: {', '.join(sorted(allowed))})"
        )
    return data


def _read_credentials(path: Path) -> Credentials | None:
    data = _read_toml(path, allowed={"client_id", "client_secret"})
    if not data:
        return None
    client_id = data.get("client_id")
    secret = data.get("client_secret")
    if not isinstance(client_id, str) or not isinstance(secret, str) or not client_id.strip() or not secret.strip():
        raise ConfigError(f"{path}: needs client_id and client_secret, both in quotes")
    return Credentials(client_id.strip(), secret.strip())
