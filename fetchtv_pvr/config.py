"""Settings from environment variables."""
from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from collections.abc import Mapping

LOG_LEVELS = ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')


class ConfigError(ValueError):
    pass


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name, '').strip().lower()
    if not raw:
        return default
    if raw in ('1', 'true', 'yes', 'on'):
        return True
    if raw in ('0', 'false', 'no', 'off'):
        return False
    raise ConfigError(f'{name} must be true or false, not {raw!r}')


def _networks(env: Mapping[str, str], name: str) -> tuple:
    try:
        return tuple(ipaddress.ip_network(item.strip(), strict=False)
                     for item in env.get(name, '').split(',') if item.strip())
    except ValueError as error:
        raise ConfigError(f'{name} must be addresses or networks such as 172.16.0.0/12: {error}') from None


def _level(env: Mapping[str, str], name: str, default: str) -> str:
    level = (env.get(name, '').strip() or default).upper()
    if level not in LOG_LEVELS:
        raise ConfigError(f'{name} must be one of {", ".join(LOG_LEVELS)}')
    return level


def _int(env: Mapping[str, str], name: str, default: int, minimum: int = 0) -> int:
    raw = env.get(name, '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f'{name} must be a whole number, not {raw!r}') from None
    if value < minimum:
        raise ConfigError(f'{name} must be at least {minimum}')
    return value


def _front_ends(env: Mapping[str, str], hdhomerun: bool, nextpvr: bool) -> tuple[bool, bool, str]:
    """HDHOMERUN and NEXTPVR (at least one on), and the NextPVR clients' PIN"""
    hdhomerun, nextpvr = _bool(env, 'HDHOMERUN', hdhomerun), _bool(env, 'NEXTPVR', nextpvr)
    if not hdhomerun and not nextpvr:
        raise ConfigError('Turn on HDHOMERUN, NEXTPVR or both')
    pin = env.get('NEXTPVR_PIN', '').strip() or '0000'
    if not re.fullmatch(r'\d{4,12}', pin):
        raise ConfigError('NEXTPVR_PIN must be 4 to 12 digits')
    return hdhomerun, nextpvr, pin


@dataclass(frozen=True)
class Settings:
    activation_code: str = field(repr=False)
    pin: str = field(repr=False)
    # Listens on every interface: clients on the local network find it like a real HDHomeRun
    host: str = '0.0.0.0'  # noqa: S104
    port: int = 5004
    base_url: str | None = None  # e.g. http://192.168.1.10:5004; default: from each request's Host
    data_dir: Path = Path('data')
    tuner_count: int = 2
    idle_seconds: int = 3  # only to cover a player reconnecting at once (Jellyfin does, within 0.1 s)
    friendly_name: str = 'FetchTV PVR'
    terminal_id: str | None = None  # which box, if the account has several
    timezone: str = 'Australia/Sydney'
    log_level: str = 'INFO'
    pyfetchtv_log_level: str = 'WARNING'  # INFO logs every message to and from the box
    discovery: bool = True  # answer HDHomeRun discovery on UDP port 65001
    hdhomerun: bool = True  # the HDHomeRun tuner and XMLTV guide (media servers record with their own DVR)
    nextpvr: bool = False  # the NextPVR backend (recordings stay on the box; clients may delete any of them)
    nextpvr_pin: str = field(default='0000', repr=False)  # NextPVR clients log in with this
    tmdb_api_key: str = field(default='', repr=False)  # TMDB API key or read access token: show and movie artwork
    # Reverse proxies (e.g. Caddy) whose X-Forwarded-Proto/-Host headers are believed
    trusted_proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()

    @property
    def channels_file(self) -> Path:
        return self.data_dir / 'channels.json'

    @property
    def artwork_folder(self) -> Path:
        return self.data_dir / 'artwork'

    @property
    def state_file(self) -> Path:
        return self.data_dir / 'state.json'

    @property
    def device_id_file(self) -> Path:
        return self.data_dir / 'device-id'

    @property
    def log_file(self) -> Path:
        return self.data_dir / 'logs' / 'fetchtv-pvr.log'

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        code = env.get('ACTIVATION_CODE', '').strip()
        pin = env.get('PIN', '').strip()
        if not code or not pin:
            raise ConfigError('ACTIVATION_CODE and PIN must be set')
        base_url = env.get('BASE_URL', '').strip().rstrip('/') or None
        if base_url and urlsplit(base_url).scheme not in ('http', 'https'):
            raise ConfigError('BASE_URL must start with http:// or https://')
        hdhomerun, nextpvr, nextpvr_pin = _front_ends(env, cls.hdhomerun, cls.nextpvr)
        return cls(
            activation_code=code,
            pin=pin,
            host=env.get('HOST', cls.host).strip() or cls.host,
            port=_int(env, 'PORT', cls.port, minimum=1),
            base_url=base_url,
            data_dir=Path(env.get('DATA_DIR', '').strip() or cls.data_dir),
            tuner_count=_int(env, 'TUNER_COUNT', cls.tuner_count, minimum=1),
            idle_seconds=_int(env, 'IDLE_SECONDS', cls.idle_seconds),
            friendly_name=env.get('FRIENDLY_NAME', '').strip() or cls.friendly_name,
            terminal_id=env.get('TERMINAL_ID', '').strip() or None,
            timezone=env.get('TZ', '').strip() or cls.timezone,
            log_level=_level(env, 'LOG_LEVEL', cls.log_level),
            pyfetchtv_log_level=_level(env, 'PYFETCHTV_LOG_LEVEL', cls.pyfetchtv_log_level),
            discovery=_bool(env, 'DISCOVERY', cls.discovery),
            trusted_proxies=_networks(env, 'TRUSTED_PROXIES'),
            hdhomerun=hdhomerun,
            nextpvr=nextpvr,
            nextpvr_pin=nextpvr_pin,
            tmdb_api_key=env.get('TMDB_API_KEY', '').strip(),
        )
