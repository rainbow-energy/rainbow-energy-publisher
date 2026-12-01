"""Long-running service loop for rainbow-energy-publisher."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from time import monotonic as default_monotonic
from time import sleep as default_sleep

from rainbow_energy_modbus_client import Client, ClientError
from rainbow_energy_modbus_client.decode import Measurement
from rainbow_energy_modbus_client.device import RegisterTransport
from rainbow_energy_modbus_client.profiles import DeviceProfile

from rainbow_energy_publisher.commands import (
    CommandQueue,
    subscribe_commands,
    writable_keys,
)
from rainbow_energy_publisher.config import DEFAULT_LOG_LEVEL
from rainbow_energy_publisher.mqtt import MqttClient
from rainbow_energy_publisher.publisher import MeasurementPublisher

logger = logging.getLogger(__name__)


def configure_logging(level: str = DEFAULT_LOG_LEVEL) -> None:
    """Configure root logging; *level* is a standard logging name (e.g. INFO)."""
    resolved = getattr(logging, level.upper(), logging.INFO)
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=resolved,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    else:
        root.setLevel(resolved)


def run_service(
    *,
    reader: RegisterTransport,
    profile: DeviceProfile,
    keys: Sequence[str],
    interval: float = 1.0,
    background_interval: float = 30.0,
    sleep: Callable[[float], None] = default_sleep,
    monotonic: Callable[[], float] = default_monotonic,
    iterations: int | None = None,
    log_level: str = DEFAULT_LOG_LEVEL,
    publisher: MeasurementPublisher | None = None,
    all_keys: bool = False,
    accept_writes: bool = False,
    mqtt_client: MqttClient | None = None,
    topic_prefix: str | None = None,
) -> None:
    """Poll measurements until interrupted or iterations complete."""
    configure_logging(log_level)

    resolved_keys = _resolve_keys(
        profile,
        keys,
        all_keys=all_keys,
        accept_writes=accept_writes,
    )
    if resolved_keys is None:
        return

    live_keys, background_keys = _partition_keys(profile, resolved_keys)
    client = Client(reader, profile, keys=resolved_keys)
    live_client = Client(reader, profile, keys=live_keys)
    background_client = (
        Client(reader, profile, keys=background_keys) if background_keys else None
    )
    command_queue = _start_command_subscription(
        profile=profile,
        accept_writes=accept_writes,
        mqtt_client=mqtt_client,
        topic_prefix=topic_prefix,
    )
    if mqtt_client is not None:
        register_on_connect = getattr(mqtt_client, "on_connect", None)
        if callable(register_on_connect):
            register_on_connect(
                lambda: _publish_discovery_if_enabled(
                    publisher,
                    profile,
                    resolved_keys,
                    accept_writes=accept_writes,
                )
            )
    # Initial publish; on_connect repeats this after broker reconnect.
    _publish_discovery_if_enabled(
        publisher,
        profile,
        resolved_keys,
        accept_writes=accept_writes,
    )
    _run_poll_loop(
        client,
        reader=reader,
        profile=profile,
        live_client=live_client,
        background_client=background_client,
        publisher=publisher,
        interval=interval,
        background_interval=background_interval,
        sleep=sleep,
        monotonic=monotonic,
        iterations=iterations,
        command_queue=command_queue,
        mqtt_client=mqtt_client,
        topic_prefix=topic_prefix,
    )


def _start_command_subscription(
    *,
    profile: DeviceProfile,
    accept_writes: bool,
    mqtt_client: MqttClient | None,
    topic_prefix: str | None,
) -> CommandQueue | None:
    """Subscribe to MQTT /set topics when accept_writes is enabled."""
    if not accept_writes:
        return None
    if mqtt_client is None or not topic_prefix:
        logger.warning(
            "mqtt.accept_writes is enabled but MQTT client or topic_prefix is missing; "
            "skipping command subscription"
        )
        return None

    queue = CommandQueue()
    subscribe_commands(
        client=mqtt_client,
        topic_prefix=topic_prefix,
        allowed_keys=writable_keys(profile),
        queue=queue,
    )
    return queue


def _resolve_keys(
    profile: DeviceProfile,
    keys: Sequence[str],
    *,
    all_keys: bool,
    accept_writes: bool = False,
) -> tuple[str, ...] | None:
    """Expand and filter keys; return None when nothing remains to poll."""
    if all_keys:
        keys = tuple(
            register.key
            for register in profile.registers
            if register.access == "read"
        )

    known_keys = {register.key for register in profile.registers}
    for key in keys:
        if key not in known_keys:
            logger.warning("unknown key %r; not in profile, skipping", key)

    resolved = tuple(key for key in keys if key in known_keys)
    if accept_writes:
        already = set(resolved)
        write_keys = tuple(
            register.key
            for register in profile.registers
            if register.access == "write" and register.key not in already
        )
        resolved = resolved + write_keys
    if not resolved:
        logger.error("no known keys left to poll; check config keys against profile")
        return None
    return resolved


def _partition_keys(
    profile: DeviceProfile,
    keys: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split keys into live and background poll groups.

    When every key is background, treat them as live so the fast loop still
    runs. Missing ``poll_group`` on older client builds counts as live.
    """
    registers = {register.key: register for register in profile.registers}
    live: list[str] = []
    background: list[str] = []
    for key in keys:
        group = getattr(registers[key], "poll_group", "live")
        if group == "background":
            background.append(key)
        else:
            live.append(key)
    if not live:
        return tuple(background), ()
    return tuple(live), tuple(background)


def _publish_discovery_if_enabled(
    publisher: MeasurementPublisher | None,
    profile: DeviceProfile,
    keys: Sequence[str],
    *,
    accept_writes: bool = False,
) -> None:
    """Publish Home Assistant discovery configs once when configured."""
    if publisher is None or not publisher.ha_discovery:
        return
    if publisher.device_id is None:
        logger.warning(
            "ha_discovery is enabled but mqtt.device_id is unset; "
            "skipping Home Assistant discovery"
        )
        return

    registers = {register.key: register for register in profile.registers}
    discovery_registers = tuple(
        registers[key]
        for key in keys
        if key in registers and registers[key].access == "read"
    )
    try:
        publisher.publish_discovery(
            discovery_registers,
            manufacturer=profile.manufacturer,
            model=profile.model,
        )
        if accept_writes:
            publisher.publish_control_discovery(
                tuple(
                    register
                    for register in profile.registers
                    if register.access == "write"
                ),
                manufacturer=profile.manufacturer,
                model=profile.model,
            )
    except OSError as error:
        logger.error("discovery publish failed: %s", error, exc_info=error)


def _run_poll_loop(
    client: Client,
    *,
    reader: RegisterTransport,
    profile: DeviceProfile,
    live_client: Client,
    background_client: Client | None,
    publisher: MeasurementPublisher | None,
    interval: float,
    background_interval: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    iterations: int | None,
    command_queue: CommandQueue | None,
    mqtt_client: MqttClient | None = None,
    topic_prefix: str | None = None,
) -> None:
    """Poll live keys every interval; background keys on a slower cadence."""

    def apply_writes() -> None:
        _apply_pending_writes(
            client,
            command_queue,
            reader=reader,
            profile=profile,
            publisher=publisher,
            mqtt_client=mqtt_client,
            topic_prefix=topic_prefix,
        )

    def poll_and_publish(target: Client) -> None:
        try:
            measurements = target.poll(on_error=_on_poll_error)
        except ClientError as error:
            _on_poll_error(error)
            return
        _log_measurements(measurements)
        _publish_measurements(publisher, measurements)

    next_background = monotonic()
    completed = 0
    try:
        while True:
            apply_writes()
            poll_and_publish(live_client)
            if background_client is not None and monotonic() >= next_background:
                poll_and_publish(background_client)
                next_background = monotonic() + background_interval
            completed += 1
            if iterations is not None and completed >= iterations:
                break
            sleep(interval)
    except KeyboardInterrupt:
        return


def _apply_pending_writes(
    client: Client,
    command_queue: CommandQueue | None,
    *,
    reader: RegisterTransport,
    profile: DeviceProfile,
    publisher: MeasurementPublisher | None = None,
    mqtt_client: MqttClient | None = None,
    topic_prefix: str | None = None,
) -> None:
    """Drain queued MQTT commands and write them one key at a time."""
    if command_queue is None:
        return
    pending = command_queue.drain()
    if not pending:
        return
    for key, value in pending.items():
        try:
            client.write({key: value})
        except ClientError as error:
            logger.error("write failed: %s", error, exc_info=error)
            _publish_write_response(
                mqtt_client,
                topic_prefix,
                f"Error: {error}",
            )
        else:
            _publish_write_response(mqtt_client, topic_prefix, "Saved")
            _refresh_written_key(
                reader,
                profile,
                key,
                publisher=publisher,
            )


def _refresh_written_key(
    reader: RegisterTransport,
    profile: DeviceProfile,
    key: str,
    *,
    publisher: MeasurementPublisher | None,
) -> None:
    """Reread one key after a write so MQTT state does not wait for poll_group."""
    try:
        measurements = Client(reader, profile, keys=(key,)).poll(on_error=_on_poll_error)
    except ClientError as error:
        _on_poll_error(error)
        return
    _log_measurements(measurements)
    _publish_measurements(publisher, measurements)


def _publish_write_response(
    mqtt_client: MqttClient | None,
    topic_prefix: str | None,
    payload: str,
) -> None:
    """Publish a Saved/Error payload for the latest MQTT write command."""
    if mqtt_client is None or not topic_prefix:
        return
    topic = f"{topic_prefix.rstrip('/')}/set/response"
    try:
        mqtt_client.publish(topic, payload, retain=False)
    except OSError as error:
        logger.error("write response publish failed: %s", error, exc_info=error)


def _on_poll_error(error: ClientError) -> None:
    """Log a Client poll failure and continue the loop."""
    logger.error("poll failed: %s", error, exc_info=error)


def _log_measurements(measurements: Sequence[Measurement]) -> None:
    """Log each measurement at INFO."""
    for measurement in measurements:
        logger.info(
            "%s=%s %s",
            measurement.key,
            measurement.value,
            measurement.unit,
        )


def _publish_measurements(
    publisher: MeasurementPublisher | None,
    measurements: Sequence[Measurement],
) -> None:
    """Publish measurements when a publisher is configured."""
    if publisher is None:
        return
    try:
        publisher.publish(measurements)
    except OSError as error:
        logger.error("publish failed: %s", error, exc_info=error)
