"""Command-line entry point for the MQTT publisher service."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from pymodbus.client import ModbusSerialClient, ModbusTcpClient
from rainbow_energy_modbus_client import ModbusReader
from rainbow_energy_modbus_client.profiles import DeviceProfile, ProfileError, load_profile

from rainbow_energy_publisher.config import (
    ConfigError,
    InverterConfig,
    ServiceConfig,
    load_config,
)
from rainbow_energy_publisher.mqtt import MqttClient, connect_mqtt_client
from rainbow_energy_publisher.publisher import MeasurementPublisher
from rainbow_energy_publisher.service import InverterBinding, run_service
from rainbow_energy_publisher.telemetry import build_telemetry

PROFILE_DIR = Path("/profiles")


def main(argv: list[str] | None = None) -> int:
    """Load --config, open Modbus, and run the poll loop until interrupted."""
    config_path = _parse_args(argv)

    try:
        config = load_config(config_path)
    except ConfigError as error:
        return _fail("config error", error)

    try:
        profile = _load_profile(config)
    except (OSError, ProfileError) as error:
        return _fail("profile error", error)

    try:
        mqtt_client = _connect_mqtt(config)
    except OSError as error:
        return _fail("mqtt error", error)

    try:
        return _run_with_modbus(config, profile, mqtt_client)
    finally:
        mqtt_client.close()


def _parse_args(argv: list[str] | None) -> Path:
    """Parse CLI arguments and return the config path."""
    parser = argparse.ArgumentParser(prog="rainbow-energy-publisher")
    parser.add_argument(
        "--config",
        type=Path,
        required=True,
        help="Path to the service YAML config file",
    )
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    return args.config


def _fail(prefix: str, error: BaseException) -> int:
    """Print a prefixed error to stderr and return exit code 2."""
    print(f"{prefix}: {error}", file=sys.stderr)
    return 2


def _load_profile(config: ServiceConfig) -> DeviceProfile:
    """Load the configured profile from profile_path or /profiles/{name}.yaml."""
    if config.profile_path is not None:
        return load_profile(config.profile_path)
    return load_profile(PROFILE_DIR / f"{config.profile}.yaml")


def _open_shared_client(config: ServiceConfig) -> ModbusSerialClient | ModbusTcpClient:
    """Open one Modbus TCP or serial client shared by all inverters."""
    if config.modbus.tcp is not None:
        return ModbusTcpClient(
            host=config.modbus.tcp.host,
            port=config.modbus.tcp.port,
        )
    assert config.modbus.usb is not None
    return ModbusSerialClient(port=config.modbus.usb.port, baudrate=9600)


def _reader_for_inverter(
    config: ServiceConfig,
    inverter: InverterConfig,
    client: ModbusSerialClient | ModbusTcpClient,
) -> ModbusReader:
    """Build a ModbusReader for one unit id on the shared client."""
    if config.modbus.tcp is not None:
        return ModbusReader.tcp(
            host=config.modbus.tcp.host,
            port=config.modbus.tcp.port,
            device_id=inverter.device_id,
            client=client,
        )
    assert config.modbus.usb is not None
    return ModbusReader.serial(
        port=config.modbus.usb.port,
        device_id=inverter.device_id,
        client=client,
    )


def _connect_mqtt(config: ServiceConfig) -> MqttClient:
    """Connect to the configured MQTT broker."""
    return connect_mqtt_client(
        host=config.mqtt.host,
        port=config.mqtt.port,
        username=config.mqtt.username,
        password=config.mqtt.password,
    )


def _build_publisher(
    config: ServiceConfig,
    mqtt_client: MqttClient,
    inverter: InverterConfig,
) -> MeasurementPublisher:
    """Create a measurement publisher for one inverter namespace."""
    return MeasurementPublisher(
        client=mqtt_client,
        topic_prefix=inverter.topic_prefix,
        retain=config.mqtt.retain,
        device_id=inverter.ha_device_id,
        discovery_prefix=config.mqtt.discovery_prefix,
        ha_discovery=config.mqtt.ha_discovery,
    )


def _build_totals_publisher(
    config: ServiceConfig,
    mqtt_client: MqttClient,
) -> MeasurementPublisher:
    """Create a publisher for site-level aggregate totals."""
    base = config.mqtt.topic_prefix.rstrip("/")
    return MeasurementPublisher(
        client=mqtt_client,
        topic_prefix=f"{base}/total",
        retain=config.mqtt.retain,
        device_id="total",
        discovery_prefix=config.mqtt.discovery_prefix,
        ha_discovery=config.mqtt.ha_discovery,
    )


def _run_with_modbus(
    config: ServiceConfig,
    profile: DeviceProfile,
    mqtt_client: MqttClient,
) -> int:
    """Open Modbus and run the service loop; return a process exit code."""
    client = _open_shared_client(config)
    try:
        if not client.connect():
            return _fail("modbus error", OSError("modbus connect failed"))
        bindings = tuple(
            InverterBinding(
                id=inverter.id,
                reader=_reader_for_inverter(config, inverter, client),
                publisher=_build_publisher(config, mqtt_client, inverter),
                topic_prefix=inverter.topic_prefix,
            )
            for inverter in config.inverters
        )
        telemetry = build_telemetry(config.otel) if config.otel is not None else None
        try:
            run_service(
                profile=profile,
                keys=config.keys,
                all_keys=config.all_keys,
                interval=config.interval,
                background_interval=config.background_interval,
                log_level=config.log_level,
                accept_writes=config.mqtt.accept_writes,
                mqtt_client=mqtt_client,
                inverters=bindings,
                totals_publisher=_build_totals_publisher(config, mqtt_client),
                telemetry=telemetry,
            )
        finally:
            if telemetry is not None:
                telemetry.shutdown()
    except OSError as error:
        return _fail("modbus error", error)
    finally:
        client.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
