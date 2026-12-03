"""Load and validate rainbow-energy-publisher YAML configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_LOG_LEVEL = "INFO"


class ConfigError(ValueError):
    """Raised when service configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class ModbusTcpConfig:
    """Modbus TCP gateway settings."""

    host: str
    port: int


@dataclass(frozen=True, slots=True)
class ModbusUsbConfig:
    """Modbus RTU serial port settings."""

    port: str


@dataclass(frozen=True, slots=True)
class ModbusConfig:
    """Modbus transport settings (exactly one of tcp or usb)."""

    device_id: int | None
    tcp: ModbusTcpConfig | None
    usb: ModbusUsbConfig | None


@dataclass(frozen=True, slots=True)
class InverterConfig:
    """One inverter on a shared Modbus transport."""

    id: str
    device_id: int
    topic_prefix: str
    ha_device_id: str | None


@dataclass(frozen=True, slots=True)
class MqttConfig:
    """MQTT broker and publish settings."""

    host: str
    port: int
    topic_prefix: str
    username: str | None
    password: str | None
    retain: bool
    device_id: str | None
    ha_discovery: bool
    discovery_prefix: str
    accept_writes: bool


@dataclass(frozen=True, slots=True)
class OtelConfig:
    """OpenTelemetry metrics export settings (OTLP)."""

    endpoint: str
    protocol: str
    service_name: str


@dataclass(frozen=True, slots=True)
class ServiceConfig:
    """Settings for the long-running Modbus poll service."""

    interval: float
    background_interval: float
    keys: tuple[str, ...]
    all_keys: bool
    profile: str | None
    profile_path: Path | None
    modbus: ModbusConfig
    mqtt: MqttConfig
    inverters: tuple[InverterConfig, ...]
    log_level: str
    otel: OtelConfig | None


def load_config(path: Path) -> ServiceConfig:
    """Load service settings from a YAML config file."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ConfigError(f"cannot read config {path}: {error}") from error

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ConfigError(f"invalid YAML: {error}") from error

    root = _require_mapping(raw, "config")

    profile = root.get("profile")
    profile_path = root.get("profile_path")
    if (profile is None) == (profile_path is None):
        raise ConfigError("set exactly one of profile or profile_path")

    keys, all_keys = _parse_keys(root.get("keys"))
    modbus, inverters_raw = _load_modbus_and_inverters(
        root.get("modbus"),
        root.get("inverters"),
    )
    mqtt = _load_mqtt(root.get("mqtt"), multi_inverter=bool(inverters_raw))
    inverters = _resolve_inverters(
        inverters_raw,
        modbus_device_id=modbus.device_id,
        mqtt=mqtt,
    )

    return ServiceConfig(
        interval=_as_float(_require(root, "interval", "interval"), "interval"),
        background_interval=_as_float(
            root.get("background_interval", 30.0),
            "background_interval",
        ),
        keys=keys,
        all_keys=all_keys,
        profile=profile,
        profile_path=Path(profile_path) if profile_path is not None else None,
        modbus=modbus,
        mqtt=mqtt,
        inverters=inverters,
        log_level=str(root.get("log_level", DEFAULT_LOG_LEVEL)).upper(),
        otel=_load_otel(root.get("otel")),
    )


def _load_modbus_and_inverters(
    modbus_raw: object,
    inverters_raw: object,
) -> tuple[ModbusConfig, list[dict[str, Any]] | None]:
    """Parse modbus transport and optional inverters list with XOR device_id."""
    modbus = _require_mapping(modbus_raw, "modbus")
    tcp_raw = modbus.get("tcp")
    usb_raw = modbus.get("usb")
    if (tcp_raw is None) == (usb_raw is None):
        raise ConfigError("set exactly one of modbus.tcp or modbus.usb")

    tcp: ModbusTcpConfig | None = None
    usb: ModbusUsbConfig | None = None
    if tcp_raw is not None:
        tcp_mapping = _require_mapping(tcp_raw, "modbus.tcp")
        tcp = ModbusTcpConfig(
            host=str(_require(tcp_mapping, "host", "modbus.tcp.host")),
            port=_as_int(tcp_mapping.get("port", 502), "modbus.tcp.port"),
        )
    if usb_raw is not None:
        usb_mapping = _require_mapping(usb_raw, "modbus.usb")
        usb = ModbusUsbConfig(
            port=str(_require(usb_mapping, "port", "modbus.usb.port")),
        )

    has_explicit_device_id = (
        "device_id" in modbus and modbus.get("device_id") is not None
    )
    has_inverters = inverters_raw is not None
    if has_inverters and has_explicit_device_id:
        raise ConfigError("set exactly one of modbus.device_id or inverters")

    parsed_inverters: list[dict[str, Any]] | None = None
    device_id: int | None = None
    if has_inverters:
        if not isinstance(inverters_raw, list) or not inverters_raw:
            raise ConfigError("inverters must be a non-empty list")
        parsed_inverters = []
        for index, item in enumerate(inverters_raw):
            mapping = _require_mapping(item, f"inverters.{index}")
            parsed_inverters.append(mapping)
    else:
        device_id = _as_int(modbus.get("device_id", 1), "modbus.device_id")

    return (
        ModbusConfig(device_id=device_id, tcp=tcp, usb=usb),
        parsed_inverters,
    )


def _resolve_inverters(
    inverters_raw: list[dict[str, Any]] | None,
    *,
    modbus_device_id: int | None,
    mqtt: MqttConfig,
) -> tuple[InverterConfig, ...]:
    """Build inverter configs from the multi list or classic single fields."""
    base_prefix = mqtt.topic_prefix.rstrip("/")
    if inverters_raw is None:
        assert modbus_device_id is not None
        if not mqtt.device_id:
            raise ConfigError("missing mqtt.device_id")
        inverter_id = mqtt.device_id
        return (
            InverterConfig(
                id=inverter_id,
                device_id=modbus_device_id,
                topic_prefix=f"{base_prefix}/{inverter_id}",
                ha_device_id=inverter_id,
            ),
        )

    inverters: list[InverterConfig] = []
    seen_ids: set[str] = set()
    seen_device_ids: set[int] = set()
    for index, mapping in enumerate(inverters_raw):
        inverter_id = str(_require(mapping, "id", f"inverters.{index}.id")).strip()
        if not inverter_id:
            raise ConfigError(f"missing inverters.{index}.id")
        if inverter_id in seen_ids:
            raise ConfigError(f"duplicate inverter id: {inverter_id}")
        seen_ids.add(inverter_id)

        device_id = _as_int(
            _require(mapping, "device_id", f"inverters.{index}.device_id"),
            f"inverters.{index}.device_id",
        )
        if not 1 <= device_id <= 247:
            raise ConfigError(
                f"inverters.{index}.device_id must be between 1 and 247"
            )
        if device_id in seen_device_ids:
            raise ConfigError(f"duplicate inverter device_id: {device_id}")
        seen_device_ids.add(device_id)

        inverters.append(
            InverterConfig(
                id=inverter_id,
                device_id=device_id,
                topic_prefix=f"{base_prefix}/{inverter_id}",
                ha_device_id=inverter_id,
            )
        )
    return tuple(inverters)


def _load_mqtt(raw: object, *, multi_inverter: bool) -> MqttConfig:
    """Parse the mqtt section into MqttConfig."""
    mqtt = _require_mapping(raw, "mqtt")
    device_id_raw = mqtt.get("device_id")
    if multi_inverter and device_id_raw is not None:
        raise ConfigError("mqtt.device_id cannot be set when inverters is set")
    return MqttConfig(
        host=str(_require(mqtt, "host", "mqtt.host")),
        port=_as_int(mqtt.get("port", 1883), "mqtt.port"),
        topic_prefix=str(_require(mqtt, "topic_prefix", "mqtt.topic_prefix")),
        username=_optional_secret("MQTT_USERNAME", mqtt.get("username")),
        password=_optional_secret("MQTT_PASSWORD", mqtt.get("password")),
        retain=bool(mqtt.get("retain", True)),
        device_id=None if device_id_raw is None else str(device_id_raw),
        ha_discovery=bool(mqtt.get("ha_discovery", False)),
        discovery_prefix=str(mqtt.get("discovery_prefix", "homeassistant")),
        accept_writes=bool(mqtt.get("accept_writes", False)),
    )



def _load_otel(raw: object) -> OtelConfig | None:
    """Parse optional otel export settings; None when omitted or disabled."""
    if raw is None:
        return None
    otel = _require_mapping(raw, "otel")
    if not bool(otel.get("enabled", False)):
        return None
    protocol = str(otel.get("protocol", "http")).lower()
    if protocol not in {"http", "grpc"}:
        raise ConfigError("otel.protocol must be http or grpc")
    return OtelConfig(
        endpoint=str(_require(otel, "endpoint", "otel.endpoint")),
        protocol=protocol,
        service_name=str(otel.get("service_name", "rainbow-energy-publisher")),
    )


def _require_mapping(value: object, path: str) -> dict[str, Any]:
    """Return *value* as a mapping or raise ConfigError."""
    if value is None:
        raise ConfigError(f"missing {path}")
    if not isinstance(value, dict):
        raise ConfigError(f"{path} must be a mapping")
    return value


def _require(mapping: dict[str, Any], key: str, path: str) -> object:
    """Return mapping[key] or raise ConfigError when missing/null."""
    if key not in mapping or mapping[key] is None:
        raise ConfigError(f"missing {path}")
    return mapping[key]


def _as_float(value: object, path: str) -> float:
    """Parse *value* as float or raise ConfigError."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as error:
        raise ConfigError(f"invalid {path}: {value!r}") from error


def _as_int(value: object, path: str) -> int:
    """Parse *value* as int or raise ConfigError."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as error:
        raise ConfigError(f"invalid {path}: {value!r}") from error


def _parse_keys(raw_keys: object) -> tuple[tuple[str, ...], bool]:
    """Return keys and whether to expand to all readable profile registers."""
    if raw_keys == "*":
        return (), True
    if isinstance(raw_keys, list):
        return tuple(raw_keys), False
    raise ConfigError('keys must be a list of names or "*"')


def _optional_secret(env_name: str, yaml_value: object) -> str | None:
    """Return an env override, else the YAML value, else None."""
    if env_name in os.environ:
        value = os.environ[env_name]
    else:
        value = yaml_value
    if value is None:
        return None
    text = str(value)
    return text or None
