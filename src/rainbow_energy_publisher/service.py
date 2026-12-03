"""Long-running service loop for rainbow-energy-publisher."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from time import monotonic as default_monotonic
from time import sleep as default_sleep

from rainbow_energy_modbus_client import Client, ClientError
from rainbow_energy_modbus_client.decode import Measurement
from rainbow_energy_modbus_client.device import RegisterTransport
from rainbow_energy_modbus_client.profiles import (
    DeviceProfile,
    RegisterDefinition,
    SiteTotalDefinition,
    registers_with_aggregate,
    site_total_source_keys,
)

from rainbow_energy_publisher.commands import (
    CommandQueue,
    subscribe_commands,
    writable_keys,
)
from rainbow_energy_publisher.config import DEFAULT_LOG_LEVEL
from rainbow_energy_publisher.mqtt import MqttClient
from rainbow_energy_publisher.publisher import MeasurementPublisher
from rainbow_energy_publisher.telemetry import TelemetryExporter

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class InverterBinding:
    """One inverter's Modbus transport and MQTT publish context."""

    id: str
    reader: RegisterTransport
    publisher: MeasurementPublisher | None = None
    topic_prefix: str | None = None


@dataclass(frozen=True, slots=True)
class _InverterRuntime:
    """Resolved clients and command queue for one inverter."""

    binding: InverterBinding
    client: Client
    live_client: Client
    background_client: Client | None
    command_queue: CommandQueue | None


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
    profile: DeviceProfile,
    keys: Sequence[str],
    reader: RegisterTransport | None = None,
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
    inverters: Sequence[InverterBinding] | None = None,
    totals_publisher: MeasurementPublisher | None = None,
    telemetry: TelemetryExporter | None = None,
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

    bindings = _resolve_bindings(
        inverters=inverters,
        reader=reader,
        publisher=publisher,
        topic_prefix=topic_prefix,
    )
    live_keys, background_keys = _partition_keys(profile, resolved_keys)
    runtimes = tuple(
        _build_runtime(
            binding,
            profile=profile,
            resolved_keys=resolved_keys,
            live_keys=live_keys,
            background_keys=background_keys,
            accept_writes=accept_writes,
            mqtt_client=mqtt_client,
        )
        for binding in bindings
    )

    def publish_all_discovery() -> None:
        for runtime in runtimes:
            _publish_discovery_if_enabled(
                runtime.binding.publisher,
                profile,
                resolved_keys,
                accept_writes=accept_writes,
            )
        _publish_totals_discovery_if_enabled(
            totals_publisher,
            profile,
            resolved_keys,
        )

    if mqtt_client is not None:
        register_on_connect = getattr(mqtt_client, "on_connect", None)
        if callable(register_on_connect):
            register_on_connect(publish_all_discovery)
    publish_all_discovery()
    _run_poll_loop(
        runtimes,
        profile=profile,
        interval=interval,
        background_interval=background_interval,
        sleep=sleep,
        monotonic=monotonic,
        iterations=iterations,
        mqtt_client=mqtt_client,
        totals_publisher=totals_publisher,
        telemetry=telemetry,
    )


def _resolve_bindings(
    *,
    inverters: Sequence[InverterBinding] | None,
    reader: RegisterTransport | None,
    publisher: MeasurementPublisher | None,
    topic_prefix: str | None,
) -> tuple[InverterBinding, ...]:
    """Return explicit inverter bindings or a single classic binding."""
    if inverters is not None:
        if not inverters:
            raise ValueError("inverters must not be empty")
        return tuple(inverters)
    if reader is None:
        raise ValueError("reader or inverters is required")
    return (
        InverterBinding(
            id="inverter",
            reader=reader,
            publisher=publisher,
            topic_prefix=topic_prefix,
        ),
    )


def _build_runtime(
    binding: InverterBinding,
    *,
    profile: DeviceProfile,
    resolved_keys: Sequence[str],
    live_keys: Sequence[str],
    background_keys: Sequence[str],
    accept_writes: bool,
    mqtt_client: MqttClient | None,
) -> _InverterRuntime:
    """Build Modbus clients and optional command subscription for one inverter."""
    background_client = (
        Client(binding.reader, profile, keys=background_keys)
        if background_keys
        else None
    )
    return _InverterRuntime(
        binding=binding,
        client=Client(binding.reader, profile, keys=resolved_keys),
        live_client=Client(binding.reader, profile, keys=live_keys),
        background_client=background_client,
        command_queue=_start_command_subscription(
            profile=profile,
            accept_writes=accept_writes,
            mqtt_client=mqtt_client,
            topic_prefix=binding.topic_prefix,
        ),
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


def _site_total_as_register(site_total: SiteTotalDefinition) -> RegisterDefinition:
    """Adapt a site total into a register shape for Home Assistant discovery."""
    return RegisterDefinition(
        key=site_total.key,
        name=site_total.name,
        data_type="int16",
        unit=site_total.unit,
        access="read",
    )


def _publish_totals_discovery_if_enabled(
    publisher: MeasurementPublisher | None,
    profile: DeviceProfile,
    keys: Sequence[str],
) -> None:
    """Publish HA discovery for site-total aggregate registers."""
    if publisher is None or not publisher.ha_discovery:
        return
    if publisher.device_id is None:
        return
    selected = set(keys)
    registers = list(
        register
        for register in registers_with_aggregate(profile)
        if register.key in selected
    )
    for site_total in profile.site_totals:
        source_keys = {source.key for source in site_total.sources}
        if source_keys and source_keys <= selected:
            registers.append(_site_total_as_register(site_total))
    if not registers:
        return
    try:
        publisher.publish_discovery(
            tuple(registers),
            manufacturer=profile.manufacturer,
            model=profile.model,
        )
    except OSError as error:
        logger.error("totals discovery publish failed: %s", error, exc_info=error)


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
    runtimes: Sequence[_InverterRuntime],
    *,
    profile: DeviceProfile,
    interval: float,
    background_interval: float,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
    iterations: int | None,
    mqtt_client: MqttClient | None = None,
    totals_publisher: MeasurementPublisher | None = None,
    telemetry: TelemetryExporter | None = None,
) -> None:
    """Poll each inverter live every interval; background on a slower cadence."""
    registers_by_key = {register.key: register for register in profile.registers}
    collect_keys = _collect_keys(profile)

    def poll_and_publish(
        runtime: _InverterRuntime,
        target: Client,
        *,
        collected: dict[str, list[float]] | None = None,
    ) -> None:
        try:
            measurements = target.poll(on_error=_on_poll_error)
        except ClientError as error:
            _on_poll_error(error)
            return
        _log_measurements(measurements, inverter_id=runtime.binding.id)
        _publish_measurements(runtime.binding.publisher, measurements)
        _record_telemetry(
            telemetry,
            measurements,
            inverter_id=runtime.binding.id,
            manufacturer=profile.manufacturer,
            model=profile.model,
        )
        if collected is not None:
            _collect_aggregate_values(
                measurements,
                registers_by_key,
                collected,
                collect_keys=collect_keys,
            )

    next_background = monotonic()
    completed = 0
    try:
        while True:
            background_due = monotonic() >= next_background
            cycle_values: dict[str, list[float]] = {}
            for runtime in runtimes:
                _apply_pending_writes(
                    runtime.client,
                    runtime.command_queue,
                    reader=runtime.binding.reader,
                    profile=profile,
                    publisher=runtime.binding.publisher,
                    mqtt_client=mqtt_client,
                    topic_prefix=runtime.binding.topic_prefix,
                )
                poll_and_publish(
                    runtime,
                    runtime.live_client,
                    collected=cycle_values,
                )
                if runtime.background_client is not None and background_due:
                    poll_and_publish(
                        runtime,
                        runtime.background_client,
                        collected=cycle_values,
                    )
            _publish_aggregated_totals(
                totals_publisher,
                profile,
                registers_by_key,
                cycle_values,
                telemetry=telemetry,
            )
            if background_due:
                next_background = monotonic() + background_interval
            completed += 1
            if iterations is not None and completed >= iterations:
                break
            sleep(interval)
    except KeyboardInterrupt:
        return


def _collect_keys(profile: DeviceProfile) -> frozenset[str]:
    """Return keys collected for register aggregates and site_totals sources."""
    return frozenset(
        register.key for register in registers_with_aggregate(profile)
    ) | frozenset(site_total_source_keys(profile))


def _collect_aggregate_values(
    measurements: Sequence[Measurement],
    registers_by_key: dict[str, RegisterDefinition],
    collected: dict[str, list[float]],
    *,
    collect_keys: frozenset[str] | None = None,
) -> None:
    """Accumulate numeric values for site rollup source keys."""
    for measurement in measurements:
        if collect_keys is not None:
            if measurement.key not in collect_keys:
                continue
        else:
            register = registers_by_key.get(measurement.key)
            if register is None or register.aggregate is None:
                continue
        if isinstance(measurement.value, bool) or not isinstance(
            measurement.value, (int, float)
        ):
            continue
        collected.setdefault(measurement.key, []).append(float(measurement.value))


def _aggregate_values(mode: str, values: Sequence[float]) -> float:
    """Apply a shared aggregate mode (sum, mean, or first) to inverter values."""
    if mode == "first":
        return values[0]
    if mode == "mean":
        return sum(values) / len(values)
    return sum(values)


def _publish_aggregated_totals(
    publisher: MeasurementPublisher | None,
    profile: DeviceProfile,
    registers_by_key: dict[str, RegisterDefinition],
    collected: dict[str, list[float]],
    *,
    telemetry: TelemetryExporter | None = None,
) -> None:
    """Publish register aggregates and profile site_totals under total/."""
    if not collected:
        return
    if publisher is None and telemetry is None:
        return
    totals: list[Measurement] = []
    for key, values in collected.items():
        register = registers_by_key.get(key)
        if register is None or register.aggregate is None:
            continue
        totals.append(
            Measurement(
                key=key,
                name=register.name,
                value=_aggregate_values(register.aggregate, values),
                unit=register.unit,
            )
        )
    for site_total in profile.site_totals:
        parts: list[float] = []
        for source in site_total.sources:
            values = collected.get(source.key)
            if not values:
                break
            parts.append(_aggregate_values(source.aggregate, values))
        else:
            totals.append(
                Measurement(
                    key=site_total.key,
                    name=site_total.name,
                    value=sum(parts),
                    unit=site_total.unit,
                )
            )
    if totals:
        _publish_measurements(publisher, totals)
        _record_telemetry(
            telemetry,
            totals,
            inverter_id="total",
            manufacturer=profile.manufacturer,
            model=profile.model,
        )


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


def _log_measurements(
    measurements: Sequence[Measurement],
    *,
    inverter_id: str | None = None,
) -> None:
    """Log each measurement at INFO."""
    prefix = f"{inverter_id} " if inverter_id else ""
    for measurement in measurements:
        logger.info(
            "%s%s=%s %s",
            prefix,
            measurement.key,
            measurement.value,
            measurement.unit,
        )


def _record_telemetry(
    telemetry: TelemetryExporter | None,
    measurements: Sequence[Measurement],
    *,
    inverter_id: str,
    manufacturer: str,
    model: str,
) -> None:
    """Record measurements when telemetry is configured; keep polling on failure."""
    if telemetry is None:
        return
    try:
        telemetry.record(
            measurements,
            inverter_id=inverter_id,
            manufacturer=manufacturer,
            model=model,
        )
    except Exception as error:
        logger.error("telemetry export failed: %s", error, exc_info=error)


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
