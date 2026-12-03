"""Test loading service configuration from YAML."""

from pathlib import Path

import pytest

from rainbow_energy_publisher.config import ConfigError, load_config

_EXAMPLE_CONFIG = Path(__file__).resolve().parents[1] / "config.yaml.example"


def _write_config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_load_config_reads_mqtt_broker_settings():
    """Load MQTT host and topic prefix; default the broker port to 1883."""
    config = load_config(_EXAMPLE_CONFIG)

    assert config.mqtt.host == "mqtt.example"
    assert config.mqtt.port == 1883
    assert config.mqtt.topic_prefix == "rainbow"
    assert config.mqtt.username is None
    assert config.mqtt.password is None


def test_load_config_defaults_mqtt_publish_options_when_omitted():
    """Default retain, discovery, and related MQTT options when left out."""
    config = load_config(_EXAMPLE_CONFIG)

    assert config.mqtt.retain is True
    assert config.mqtt.device_id == "inverter_1"
    assert config.mqtt.ha_discovery is False
    assert config.mqtt.discovery_prefix == "homeassistant"
    assert config.mqtt.accept_writes is False


def test_load_config_reads_mqtt_publish_options_from_yaml(tmp_path: Path):
    """Load retain, device_id, and Home Assistant discovery options from YAML."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  retain: false
  device_id: inverter-1
  ha_discovery: true
  discovery_prefix: ha
  accept_writes: true
""",
    )

    config = load_config(path)

    assert config.mqtt.retain is False
    assert config.mqtt.device_id == "inverter-1"
    assert config.mqtt.ha_discovery is True
    assert config.mqtt.discovery_prefix == "ha"
    assert config.mqtt.accept_writes is True
    assert config.inverters[0].topic_prefix == "rainbow/energy/inverter-1"


def test_load_config_defaults_log_level_when_omitted():
    """Use INFO when log_level is left out of the example config."""
    assert load_config(_EXAMPLE_CONFIG).log_level == "INFO"


def test_load_config_defaults_background_interval_when_omitted():
    """Use 30s for background polls when background_interval is omitted."""
    assert load_config(_EXAMPLE_CONFIG).background_interval == 30.0


def test_load_config_reads_inverters_list(tmp_path: Path):
    """Load multiple inverters sharing one Modbus transport."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  usb:
    port: /dev/ttyUSB0
inverters:
  - id: inverter_1
    device_id: 1
  - id: inverter_2
    device_id: 2
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
""",
    )

    config = load_config(path)

    assert config.modbus.device_id is None
    assert config.mqtt.device_id is None
    assert len(config.inverters) == 2
    assert config.inverters[0].id == "inverter_1"
    assert config.inverters[0].device_id == 1
    assert config.inverters[0].topic_prefix == "rainbow/inverter_1"
    assert config.inverters[0].ha_device_id == "inverter_1"
    assert config.inverters[1].id == "inverter_2"
    assert config.inverters[1].device_id == 2
    assert config.inverters[1].topic_prefix == "rainbow/inverter_2"


def test_load_config_synthesizes_single_inverter_from_classic_fields():
    """Classic mqtt.device_id is always prepended under topic_prefix."""
    config = load_config(_EXAMPLE_CONFIG)

    assert config.modbus.device_id == 1
    assert len(config.inverters) == 1
    assert config.inverters[0].id == "inverter_1"
    assert config.inverters[0].device_id == 1
    assert config.inverters[0].topic_prefix == "rainbow/inverter_1"
    assert config.inverters[0].ha_device_id == "inverter_1"


def test_load_config_rejects_missing_mqtt_device_id_for_single_inverter(tmp_path: Path):
    """Require mqtt.device_id when not using the inverters list."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
""",
    )

    with pytest.raises(ConfigError, match="missing mqtt.device_id"):
        load_config(path)


def test_load_config_rejects_modbus_device_id_with_inverters(tmp_path: Path):
    """Reject setting both modbus.device_id and inverters."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  device_id: 1
  usb:
    port: /dev/ttyUSB0
inverters:
  - id: inverter_1
    device_id: 1
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
""",
    )

    with pytest.raises(ConfigError, match="modbus.device_id or inverters"):
        load_config(path)


def test_load_config_rejects_duplicate_inverter_ids(tmp_path: Path):
    """Reject duplicate inverter id values."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  usb:
    port: /dev/ttyUSB0
inverters:
  - id: inverter_1
    device_id: 1
  - id: inverter_1
    device_id: 2
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
""",
    )

    with pytest.raises(ConfigError, match="duplicate inverter id"):
        load_config(path)


def test_load_config_rejects_empty_inverters_list(tmp_path: Path):
    """Reject an empty inverters list."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  usb:
    port: /dev/ttyUSB0
inverters: []
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
""",
    )

    with pytest.raises(ConfigError, match="inverters must be a non-empty list"):
        load_config(path)


def test_load_config_rejects_blank_inverter_id(tmp_path: Path):
    """Reject blank inverter id strings."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  usb:
    port: /dev/ttyUSB0
inverters:
  - id: "  "
    device_id: 1
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
""",
    )

    with pytest.raises(ConfigError, match="missing inverters.0.id"):
        load_config(path)


def test_load_config_rejects_out_of_range_inverter_device_id(tmp_path: Path):
    """Reject Modbus unit ids outside 1..247."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  usb:
    port: /dev/ttyUSB0
inverters:
  - id: inverter_1
    device_id: 0
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
""",
    )

    with pytest.raises(ConfigError, match="device_id must be between 1 and 247"):
        load_config(path)


def test_load_config_rejects_duplicate_inverter_device_ids(tmp_path: Path):
    """Reject duplicate Modbus unit ids across inverters."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  usb:
    port: /dev/ttyUSB0
inverters:
  - id: inverter_1
    device_id: 1
  - id: inverter_2
    device_id: 1
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
""",
    )

    with pytest.raises(ConfigError, match="duplicate inverter device_id"):
        load_config(path)


def test_load_config_rejects_mqtt_device_id_with_inverters(tmp_path: Path):
    """Reject mqtt.device_id when using the inverters list."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  usb:
    port: /dev/ttyUSB0
inverters:
  - id: inverter_1
    device_id: 1
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
  device_id: house
""",
    )

    with pytest.raises(ConfigError, match="mqtt.device_id cannot be set"):
        load_config(path)


def test_load_config_reads_background_interval(tmp_path: Path):
    """Load an explicit background_interval from YAML."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
background_interval: 60
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
    )

    assert load_config(path).background_interval == 60.0


def test_load_config_accepts_keys_star_for_all_readable_registers(tmp_path: Path):
    """Treat keys: "*" as poll-all; leave keys empty until profile expansion."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: "*"
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
    )

    config = load_config(path)

    assert config.all_keys is True
    assert config.keys == ()


def test_load_config_rejects_invalid_keys_shape(tmp_path: Path):
    """Reject keys that are neither a list nor the "*" sentinel."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: all
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
    )

    with pytest.raises(ConfigError, match=r'keys must be a list of names or "\*"'):
        load_config(path)


def test_load_config_prefers_mqtt_auth_env_overrides(tmp_path: Path, monkeypatch):
    """Prefer MQTT_USERNAME and MQTT_PASSWORD over YAML auth fields."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
  username: from-yaml
  password: yaml-secret
""",
    )
    monkeypatch.setenv("MQTT_USERNAME", "from-env")
    monkeypatch.setenv("MQTT_PASSWORD", "env-secret")

    config = load_config(path)

    assert config.mqtt.username == "from-env"
    assert config.mqtt.password == "env-secret"


def test_load_config_reads_mqtt_auth_from_yaml(tmp_path: Path, monkeypatch):
    """Use YAML username and password when env overrides are unset."""
    monkeypatch.delenv("MQTT_USERNAME", raising=False)
    monkeypatch.delenv("MQTT_PASSWORD", raising=False)
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
  username: from-yaml
  password: yaml-secret
""",
    )

    config = load_config(path)

    assert config.mqtt.username == "from-yaml"
    assert config.mqtt.password == "yaml-secret"


def test_load_config_rejects_missing_profile_choice(tmp_path: Path):
    """Require exactly one of profile or profile_path."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
    )

    with pytest.raises(ConfigError, match="profile or profile_path"):
        load_config(path)


def test_load_config_rejects_missing_modbus_transport(tmp_path: Path):
    """Require exactly one of modbus.tcp or modbus.usb."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  device_id: 1
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
    )

    with pytest.raises(ConfigError, match="modbus.tcp or modbus.usb"):
        load_config(path)


def test_load_config_rejects_missing_mqtt_section(tmp_path: Path):
    """Report a clear error when the mqtt mapping is omitted."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
""",
    )

    with pytest.raises(ConfigError, match="missing mqtt"):
        load_config(path)


def test_load_config_rejects_missing_interval(tmp_path: Path):
    """Report a clear error when interval is omitted."""
    path = _write_config(
        tmp_path,
        """
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
    )

    with pytest.raises(ConfigError, match="missing interval"):
        load_config(path)


def test_load_config_rejects_missing_mqtt_host(tmp_path: Path):
    """Report a clear error when mqtt.host is omitted."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
    )

    with pytest.raises(ConfigError, match="missing mqtt.host"):
        load_config(path)


def test_load_config_rejects_non_mapping_mqtt(tmp_path: Path):
    """Report a clear error when mqtt is not a mapping."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt: mqtt.example
""",
    )

    with pytest.raises(ConfigError, match="mqtt must be a mapping"):
        load_config(path)


def test_load_config_rejects_non_numeric_interval(tmp_path: Path):
    """Report a clear error when interval cannot be parsed as a number."""
    path = _write_config(
        tmp_path,
        """
interval: soon
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
    )

    with pytest.raises(ConfigError, match="invalid interval"):
        load_config(path)


def test_load_config_rejects_non_numeric_mqtt_port(tmp_path: Path):
    """Report a clear error when mqtt.port cannot be parsed as an integer."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  port: open
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
    )

    with pytest.raises(ConfigError, match="invalid mqtt.port"):
        load_config(path)


def test_load_config_rejects_invalid_yaml(tmp_path: Path):
    """Report a clear error when the config file is not valid YAML."""
    path = _write_config(tmp_path, "interval: [\n")

    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(path)


def test_load_config_rejects_unreadable_file(tmp_path: Path):
    """Report a clear error when the config file cannot be read."""
    path = tmp_path / "missing.yaml"

    with pytest.raises(ConfigError, match="cannot read config"):
        load_config(path)


def test_load_config_defaults_otel_disabled_when_omitted():
    """Omit otel block → telemetry export stays off."""
    config = load_config(_EXAMPLE_CONFIG)

    assert config.otel is None


def test_load_config_reads_otel_when_enabled(tmp_path: Path):
    """Load OTLP endpoint and protocol when otel.enabled is true."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
  device_id: inverter_1
otel:
  enabled: true
  endpoint: http://alloy.example:4318
  protocol: http
  service_name: rainbow-energy-publisher
""",
    )

    config = load_config(path)

    assert config.otel is not None
    assert config.otel.endpoint == "http://alloy.example:4318"
    assert config.otel.protocol == "http"
    assert config.otel.service_name == "rainbow-energy-publisher"


def test_load_config_rejects_unknown_otel_protocol(tmp_path: Path):
    """Reject otel.protocol values other than http or grpc."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
  device_id: inverter_1
otel:
  enabled: true
  endpoint: http://alloy.example:4318
  protocol: udp
""",
    )

    with pytest.raises(ConfigError, match="otel.protocol"):
        load_config(path)


def test_load_config_ignores_otel_when_disabled(tmp_path: Path):
    """Treat otel.enabled false the same as omitting the block."""
    path = _write_config(
        tmp_path,
        """
interval: 5.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow
  device_id: inverter_1
otel:
  enabled: false
  endpoint: http://alloy.example:4318
""",
    )

    assert load_config(path).otel is None
