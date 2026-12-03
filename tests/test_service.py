"""Test the long-running service loop and CLI entry point."""

import logging
from pathlib import Path

import pytest

from rainbow_energy_modbus_client.decode import Measurement
from rainbow_energy_modbus_client.profiles import (
    DeviceProfile,
    ProfileError,
    RegisterDefinition,
    SiteTotalDefinition,
    SiteTotalSource,
)
from rainbow_energy_modbus_client.reader import (
    RegisterData,
    RegisterReadError,
    RegisterWriteError,
)

from rainbow_energy_publisher.cli import main
from rainbow_energy_publisher.publisher import MeasurementPublisher
from rainbow_energy_publisher.service import (
    InverterBinding,
    _collect_aggregate_values,
    _publish_aggregated_totals,
    _publish_totals_discovery_if_enabled,
    _publish_write_response,
    configure_logging,
    run_service,
)

class FakeReader:
    """Return canned register values without Modbus hardware."""

    def __init__(self, values: tuple[int, ...] = (85,)) -> None:
        """Store values returned by reads."""
        self.values = values
        self.reads = 0
        self.writes: list[tuple[int, tuple[int, ...]]] = []
        self.memory: dict[int, int] = {}

    def read_holding_registers(self, start_address: int, count: int) -> RegisterData:
        """Return holding-register values, preferring words from prior writes."""
        self.reads += 1
        return RegisterData(
            device_id=1,
            start_address=start_address,
            values=self._values_for_range(start_address, count),
        )

    def read_input_registers(self, start_address: int, count: int) -> RegisterData:
        """Return canned input-register values."""
        self.reads += 1
        return RegisterData(
            device_id=1,
            start_address=start_address,
            values=self._values_for_count(count),
        )

    def _values_for_count(self, count: int) -> tuple[int, ...]:
        """Repeat or truncate canned values to the requested register count."""
        if count <= len(self.values):
            return self.values[:count]
        fill = self.values[-1] if self.values else 0
        return self.values + (fill,) * (count - len(self.values))

    def _values_for_range(self, start_address: int, count: int) -> tuple[int, ...]:
        """Merge write memory over canned values for a holding-register range."""
        base = self._values_for_count(count)
        return tuple(
            self.memory.get(start_address + offset, base[offset])
            for offset in range(count)
        )

    def write_holding_registers(
        self, start_address: int, values: tuple[int, ...]
    ) -> None:
        """Record holding-register writes and remember words for verify."""
        words = tuple(values)
        self.writes.append((start_address, words))
        for offset, word in enumerate(words):
            self.memory[start_address + offset] = word


def _profile() -> DeviceProfile:
    return DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="battery_soc",
                name="Battery SOC",
                address=184,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="%",
                access="read",
                count=1,
            ),
        ),
    )


def _profile_with_write() -> DeviceProfile:
    return DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="battery_soc",
                name="Battery SOC",
                address=184,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="%",
                access="read",
                count=1,
            ),
            RegisterDefinition(
                key="export_limit",
                name="Export Limit",
                address=200,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="W",
                access="write",
                count=1,
            ),
        ),
    )


def test_run_service_fetches_measurements_each_tick(caplog):
    """Poll the client on each service tick and log the readings."""
    reader = FakeReader(values=(85,))

    with caplog.at_level(logging.INFO):
        run_service(
            reader=reader,
            profile=_profile(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=2,
        )

    assert reader.reads == 2
    assert "battery_soc=85.0 %" in caplog.text


def test_run_service_rejects_empty_inverters_binding():
    """Reject an empty inverters sequence."""
    with pytest.raises(ValueError, match="inverters must not be empty"):
        run_service(
            profile=_profile(),
            keys=("battery_soc",),
            inverters=(),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
        )


def test_run_service_requires_reader_or_inverters():
    """Require either a classic reader or an inverters list."""
    with pytest.raises(ValueError, match="reader or inverters is required"):
        run_service(
            profile=_profile(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
        )


def test_run_service_polls_each_inverter_under_its_topic_prefix():
    """Poll multiple bindings sequentially and publish under distinct prefixes."""
    reader_one = FakeReader(values=(11,))
    reader_two = FakeReader(values=(22,))
    published: list[tuple[str, str]] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload))

        def close(self) -> None:
            return None

    mqtt = FakeMqtt()
    run_service(
        profile=_profile(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        inverters=(
            InverterBinding(
                id="inverter_1",
                reader=reader_one,
                publisher=MeasurementPublisher(
                    client=mqtt,
                    topic_prefix="rainbow/inverter_1",
                ),
                topic_prefix="rainbow/inverter_1",
            ),
            InverterBinding(
                id="inverter_2",
                reader=reader_two,
                publisher=MeasurementPublisher(
                    client=mqtt,
                    topic_prefix="rainbow/inverter_2",
                ),
                topic_prefix="rainbow/inverter_2",
            ),
        ),
    )

    assert reader_one.reads == 1
    assert reader_two.reads == 1
    assert ("rainbow/inverter_1/battery_soc", "11.0") in published
    assert ("rainbow/inverter_2/battery_soc", "22.0") in published


def test_run_service_publishes_aggregated_totals_across_inverters():
    """Publish profile aggregate keys under totals topic_prefix after each cycle."""

    class AddressReader(FakeReader):
        def __init__(self, by_address: dict[int, int]) -> None:
            super().__init__()
            self.by_address = by_address

        def read_holding_registers(self, start_address: int, count: int) -> RegisterData:
            self.reads += 1
            return RegisterData(
                device_id=1,
                start_address=start_address,
                values=tuple(
                    self.by_address[start_address + offset] for offset in range(count)
                ),
            )

    reader_one = AddressReader({184: 40, 500: 100})
    reader_two = AddressReader({184: 60, 500: 200})
    published: list[tuple[str, str]] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload))

        def close(self) -> None:
            return None

    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="battery_soc",
                name="Battery SOC",
                address=184,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="%",
                access="read",
                count=1,
                aggregate="mean",
            ),
            RegisterDefinition(
                key="pv_power",
                name="PV Power",
                address=500,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="W",
                access="read",
                count=1,
                aggregate="sum",
            ),
        ),
    )
    mqtt = FakeMqtt()
    totals = MeasurementPublisher(
        client=mqtt,
        topic_prefix="rainbow/total",
        device_id="total",
    )
    run_service(
        profile=profile,
        keys=("battery_soc", "pv_power"),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        totals_publisher=totals,
        inverters=(
            InverterBinding(
                id="inverter_1",
                reader=reader_one,
                publisher=MeasurementPublisher(
                    client=mqtt,
                    topic_prefix="rainbow/inverter_1",
                ),
                topic_prefix="rainbow/inverter_1",
            ),
            InverterBinding(
                id="inverter_2",
                reader=reader_two,
                publisher=MeasurementPublisher(
                    client=mqtt,
                    topic_prefix="rainbow/inverter_2",
                ),
                topic_prefix="rainbow/inverter_2",
            ),
        ),
    )

    assert ("rainbow/total/battery_soc", "50.0") in published
    assert ("rainbow/total/pv_power", "300.0") in published


def test_run_service_publishes_profile_site_totals_across_inverters():
    """Publish site_totals as sum/first compositions under totals topic_prefix."""

    class AddressReader(FakeReader):
        def __init__(self, by_address: dict[int, int]) -> None:
            super().__init__()
            self.by_address = by_address

        def read_holding_registers(self, start_address: int, count: int) -> RegisterData:
            self.reads += 1
            return RegisterData(
                device_id=1,
                start_address=start_address,
                values=tuple(
                    self.by_address[start_address + offset] for offset in range(count)
                ),
            )

    reader_one = AddressReader({500: 1000, 600: 400})
    reader_two = AddressReader({500: 500, 600: 999})
    published: list[tuple[str, str]] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload))

        def close(self) -> None:
            return None

    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="essential_power",
                name="Essential Power",
                address=500,
                function="holding",
                data_type="int16",
                scale=1.0,
                unit="W",
                access="read",
                count=1,
            ),
            RegisterDefinition(
                key="non_essential_power",
                name="Non Essential Power",
                address=600,
                function="holding",
                data_type="int16",
                scale=1.0,
                unit="W",
                access="read",
                count=1,
            ),
        ),
        site_totals=(
            SiteTotalDefinition(
                key="site_load_power",
                name="Site Load Power",
                unit="W",
                sources=(
                    SiteTotalSource(key="essential_power", aggregate="sum"),
                    SiteTotalSource(key="non_essential_power", aggregate="first"),
                ),
            ),
        ),
    )
    mqtt = FakeMqtt()
    totals = MeasurementPublisher(
        client=mqtt,
        topic_prefix="rainbow/total",
        device_id="total",
    )
    run_service(
        profile=profile,
        keys=("essential_power", "non_essential_power"),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        totals_publisher=totals,
        inverters=(
            InverterBinding(
                id="inverter_1",
                reader=reader_one,
                publisher=MeasurementPublisher(
                    client=mqtt,
                    topic_prefix="rainbow/inverter_1",
                ),
                topic_prefix="rainbow/inverter_1",
            ),
            InverterBinding(
                id="inverter_2",
                reader=reader_two,
                publisher=MeasurementPublisher(
                    client=mqtt,
                    topic_prefix="rainbow/inverter_2",
                ),
                topic_prefix="rainbow/inverter_2",
            ),
        ),
    )

    # sum(1000, 500) + first(400) = 1900; second inverter CT (999) ignored
    assert ("rainbow/total/site_load_power", "1900.0") in published


def test_run_service_publishes_totals_discovery_when_enabled():
    """Discover aggregate keys under the totals Home Assistant device."""
    published: list[str] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append(topic)

    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="battery_soc",
                name="Battery SOC",
                address=184,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="%",
                access="read",
                count=1,
                aggregate="mean",
            ),
        ),
    )
    mqtt = FakeMqtt()
    run_service(
        profile=profile,
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        reader=FakeReader(values=(85,)),
        publisher=MeasurementPublisher(
            client=mqtt,
            topic_prefix="rainbow/inverter_1",
            device_id="inverter_1",
            ha_discovery=True,
        ),
        totals_publisher=MeasurementPublisher(
            client=mqtt,
            topic_prefix="rainbow/total",
            device_id="total",
            ha_discovery=True,
        ),
    )

    assert "homeassistant/sensor/total/battery_soc/config" in published


def test_run_service_publishes_site_totals_discovery_when_enabled():
    """Discover profile site_totals under the totals Home Assistant device."""
    published: list[str] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append(topic)

    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="essential_power",
                name="Essential Power",
                address=500,
                function="holding",
                data_type="int16",
                scale=1.0,
                unit="W",
                access="read",
                count=1,
            ),
            RegisterDefinition(
                key="non_essential_power",
                name="Non Essential Power",
                address=600,
                function="holding",
                data_type="int16",
                scale=1.0,
                unit="W",
                access="read",
                count=1,
            ),
        ),
        site_totals=(
            SiteTotalDefinition(
                key="site_load_power",
                name="Site Load Power",
                unit="W",
                sources=(
                    SiteTotalSource(key="essential_power", aggregate="sum"),
                    SiteTotalSource(key="non_essential_power", aggregate="first"),
                ),
            ),
        ),
    )
    mqtt = FakeMqtt()
    run_service(
        profile=profile,
        keys=("essential_power", "non_essential_power"),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        reader=FakeReader(values=(100,)),
        publisher=MeasurementPublisher(
            client=mqtt,
            topic_prefix="rainbow/inverter_1",
            device_id="inverter_1",
            ha_discovery=True,
        ),
        totals_publisher=MeasurementPublisher(
            client=mqtt,
            topic_prefix="rainbow/total",
            device_id="total",
            ha_discovery=True,
        ),
    )

    assert "homeassistant/sensor/total/site_load_power/config" in published


def test_publish_aggregated_totals_skips_incomplete_site_totals():
    """Omit a site_total when any source key is missing from the cycle."""
    published: list[tuple[str, str]] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload))

    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="essential_power",
                name="Essential Power",
                address=500,
                function="holding",
                data_type="int16",
                scale=1.0,
                unit="W",
                access="read",
                count=1,
            ),
            RegisterDefinition(
                key="non_essential_power",
                name="Non Essential Power",
                address=600,
                function="holding",
                data_type="int16",
                scale=1.0,
                unit="W",
                access="read",
                count=1,
            ),
        ),
        site_totals=(
            SiteTotalDefinition(
                key="site_load_power",
                name="Site Load Power",
                unit="W",
                sources=(
                    SiteTotalSource(key="essential_power", aggregate="sum"),
                    SiteTotalSource(key="non_essential_power", aggregate="first"),
                ),
            ),
        ),
    )
    _publish_aggregated_totals(
        MeasurementPublisher(
            client=FakeMqtt(),
            topic_prefix="rainbow/total",
            device_id="total",
        ),
        profile,
        {register.key: register for register in profile.registers},
        {"essential_power": [1000.0]},
    )

    assert published == []


def test_collect_aggregate_values_skips_non_numeric_readings():
    """Ignore bool/string measurements when collecting site totals."""
    register = RegisterDefinition(
        key="mode",
        name="Mode",
        address=1,
        function="holding",
        data_type="uint16",
        scale=1.0,
        unit="",
        access="read",
        count=1,
        aggregate="sum",
    )
    collected: dict[str, list[float]] = {}
    _collect_aggregate_values(
        (
            Measurement(key="mode", name="Mode", value="auto", unit=""),
            Measurement(key="mode", name="Mode", value=True, unit=""),
            Measurement(key="missing", name="Missing", value=1.0, unit=""),
        ),
        {"mode": register},
        collected,
    )
    assert collected == {}


def test_publish_totals_discovery_skips_without_device_or_matching_keys():
    """Skip totals discovery when device_id is unset or no aggregate keys match."""
    published: list[str] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append(topic)

    profile = _profile()
    _publish_totals_discovery_if_enabled(
        MeasurementPublisher(
            client=FakeMqtt(),
            topic_prefix="rainbow/total",
            ha_discovery=True,
        ),
        profile,
        ("battery_soc",),
    )
    assert published == []

    _publish_totals_discovery_if_enabled(
        MeasurementPublisher(
            client=FakeMqtt(),
            topic_prefix="rainbow/total",
            device_id="total",
            ha_discovery=True,
        ),
        profile,
        ("battery_soc",),
    )
    assert published == []


def test_publish_totals_discovery_logs_publish_errors(caplog):
    """Log and continue when totals discovery publish fails."""

    class BoomMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            raise OSError("broker down")

    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="battery_soc",
                name="Battery SOC",
                address=184,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="%",
                access="read",
                count=1,
                aggregate="mean",
            ),
        ),
    )
    with caplog.at_level(logging.ERROR):
        _publish_totals_discovery_if_enabled(
            MeasurementPublisher(
                client=BoomMqtt(),
                topic_prefix="rainbow/total",
                device_id="total",
                ha_discovery=True,
            ),
            profile,
            ("battery_soc",),
        )
    assert "totals discovery publish failed" in caplog.text


def test_run_service_routes_writes_to_matching_inverter_only():
    """MQTT /set under inverter_2 must write only that inverter's transport."""
    reader_one = FakeReader(values=(85,))
    reader_two = FakeReader(values=(85,))
    published: list[tuple[str, str]] = []

    class FakeMqtt:
        def __init__(self) -> None:
            self._callbacks: dict[str, object] = {}

        def subscribe(self, topic: str, callback) -> None:
            self._callbacks[topic] = callback

        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload))

        def close(self) -> None:
            return None

    mqtt = FakeMqtt()
    # Subscribe happens during run_service setup; inject command after subscribe.
    original_subscribe = mqtt.subscribe

    def subscribe_and_command(topic: str, callback) -> None:
        original_subscribe(topic, callback)
        if topic == "rainbow/inverter_2/+/set":
            callback("rainbow/inverter_2/export_limit/set", "42")

    mqtt.subscribe = subscribe_and_command  # type: ignore[method-assign]

    run_service(
        profile=_profile_with_write(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        accept_writes=True,
        mqtt_client=mqtt,
        inverters=(
            InverterBinding(
                id="inverter_1",
                reader=reader_one,
                publisher=MeasurementPublisher(
                    client=mqtt,
                    topic_prefix="rainbow/inverter_1",
                ),
                topic_prefix="rainbow/inverter_1",
            ),
            InverterBinding(
                id="inverter_2",
                reader=reader_two,
                publisher=MeasurementPublisher(
                    client=mqtt,
                    topic_prefix="rainbow/inverter_2",
                ),
                topic_prefix="rainbow/inverter_2",
            ),
        ),
    )

    assert reader_one.writes == []
    assert reader_two.writes == [(200, (42,))]
    assert ("rainbow/inverter_2/set/response", "Saved") in published


def test_run_service_polls_background_keys_on_slower_cadence(caplog):
    """Poll live keys every interval; background keys only when due."""
    reader = FakeReader(values=(85,))
    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="battery_soc",
                name="Battery SOC",
                address=184,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="%",
                access="read",
                count=1,
                poll_group="live",
            ),
            RegisterDefinition(
                key="max_sell_power",
                name="Max Sell Power",
                address=245,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="W",
                access="write",
                count=1,
                poll_group="background",
            ),
        ),
    )
    clock = {"now": 0.0}

    with caplog.at_level(logging.INFO):
        run_service(
            reader=reader,
            profile=profile,
            keys=("battery_soc", "max_sell_power"),
            interval=1.0,
            background_interval=10.0,
            sleep=lambda seconds: clock.__setitem__("now", clock["now"] + seconds),
            monotonic=lambda: clock["now"],
            iterations=3,
        )

    # Live polled 3 times; background only on the first tick (then due at t=10).
    assert reader.reads == 4
    assert "battery_soc=85.0 %" in caplog.text
    assert "max_sell_power=85.0 W" in caplog.text


def test_run_service_treats_all_background_keys_as_live(caplog):
    """When every key is background, poll them on the live interval."""
    reader = FakeReader(values=(42,))
    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="max_sell_power",
                name="Max Sell Power",
                address=245,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="W",
                access="write",
                count=1,
                poll_group="background",
            ),
        ),
    )

    with caplog.at_level(logging.INFO):
        run_service(
            reader=reader,
            profile=profile,
            keys=("max_sell_power",),
            interval=0.5,
            background_interval=30.0,
            sleep=lambda _seconds: None,
            iterations=2,
        )

    assert reader.reads == 2
    assert "max_sell_power=42.0 W" in caplog.text


def test_run_service_polls_write_keys_when_accept_writes(caplog):
    """When accept_writes is on, also poll access:write registers for state."""
    reader = FakeReader(values=(85,))

    with caplog.at_level(logging.INFO):
        run_service(
            reader=reader,
            profile=_profile_with_write(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
            accept_writes=True,
        )

    assert "battery_soc=85.0 %" in caplog.text
    assert "export_limit=85.0 W" in caplog.text


def test_run_service_writes_queued_mqtt_commands_before_poll():
    """When mqtt.accept_writes is on, drain /set topics via Client.write before polls."""
    reader = FakeReader(values=(85,))
    subscribed: list[str] = []
    published: list[tuple[str, str]] = []

    class FakeMqtt:
        def subscribe(self, topic: str, callback) -> None:
            subscribed.append(topic)
            callback("rainbow/energy/export_limit/set", "42")

        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload))

        def close(self) -> None:
            return None

    sleeps: list[float] = []

    run_service(
        reader=reader,
        profile=_profile_with_write(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda seconds: sleeps.append(seconds),
        iterations=2,
        accept_writes=True,
        mqtt_client=FakeMqtt(),
        topic_prefix="rainbow/energy",
    )

    assert subscribed == ["rainbow/energy/+/set"]
    assert reader.writes == [(200, (42,))]
    # Two poll batches plus one read-back for Client.write verify, plus one
    # post-write state reread used to publish the updated value.
    assert reader.reads == 4
    assert sleeps == [0.5]
    assert published == [("rainbow/energy/set/response", "Saved")]


def test_run_service_publishes_state_after_successful_write():
    """Reread and publish a key's state immediately after an MQTT write."""
    reader = FakeReader(values=(85,))
    published: list[tuple[str, str]] = []

    class FakeMqtt:
        def subscribe(self, topic: str, callback) -> None:
            callback("rainbow/energy/export_limit/set", "42")

        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload))

        def close(self) -> None:
            return None

    mqtt = FakeMqtt()
    run_service(
        reader=reader,
        profile=_profile_with_write(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        accept_writes=True,
        mqtt_client=mqtt,
        topic_prefix="rainbow/energy",
        publisher=MeasurementPublisher(client=mqtt, topic_prefix="rainbow/energy"),
    )

    assert ("rainbow/energy/export_limit", "42.0") in published
    assert ("rainbow/energy/set/response", "Saved") in published


def test_run_service_logs_when_post_write_refresh_fails(caplog):
    """Keep running when the post-write state reread fails."""

    class RefreshFailReader(FakeReader):
        def read_holding_registers(self, start_address: int, count: int) -> RegisterData:
            self.reads += 1
            # First read is Client.write verify; second is post-write refresh.
            if start_address == 200 and self.reads >= 2:
                raise RegisterReadError("refresh unavailable")
            return super().read_holding_registers(start_address, count)

    class FakeMqtt:
        def subscribe(self, topic: str, callback) -> None:
            callback("rainbow/energy/export_limit/set", "42")

        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            return None

        def close(self) -> None:
            return None

    with caplog.at_level(logging.ERROR):
        run_service(
            reader=RefreshFailReader(values=(85,)),
            profile=_profile_with_write(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
            accept_writes=True,
            mqtt_client=FakeMqtt(),
            topic_prefix="rainbow/energy",
        )

    assert "poll failed" in caplog.text
    assert "refresh unavailable" in caplog.text


def test_run_service_skips_command_subscribe_when_disabled():
    """Do not subscribe to /set topics when mqtt.accept_writes is false."""
    subscribed: list[str] = []

    class FakeMqtt:
        def subscribe(self, topic: str, callback) -> None:
            subscribed.append(topic)

    run_service(
        reader=FakeReader(values=(85,)),
        profile=_profile_with_write(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        accept_writes=False,
        mqtt_client=FakeMqtt(),
        topic_prefix="rainbow/energy",
    )

    assert subscribed == []


def test_run_service_warns_when_accept_writes_enabled_without_mqtt(caplog):
    """Warn and skip subscription when accept_writes is on but MQTT is missing."""
    with caplog.at_level(logging.WARNING):
        run_service(
            reader=FakeReader(values=(85,)),
            profile=_profile_with_write(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
            accept_writes=True,
            mqtt_client=None,
            topic_prefix="rainbow/energy",
        )

    assert "skipping command subscription" in caplog.text


def test_run_service_continues_when_command_write_fails(caplog):
    """Log Modbus write failures from /set topics and keep polling."""

    class BoomWriter(FakeReader):
        def write_holding_registers(
            self, start_address: int, values: tuple[int, ...]
        ) -> None:
            raise RegisterWriteError("write failed")

    published: list[tuple[str, str]] = []

    class FakeMqtt:
        def subscribe(self, topic: str, callback) -> None:
            callback("rainbow/energy/export_limit/set", "42")

        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload))

    reader = BoomWriter(values=(85,))

    with caplog.at_level(logging.ERROR):
        run_service(
            reader=reader,
            profile=_profile_with_write(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
            accept_writes=True,
            mqtt_client=FakeMqtt(),
            topic_prefix="rainbow/energy",
        )

    assert "write failed" in caplog.text
    assert reader.reads == 1
    assert len(published) == 1
    assert published[0][0] == "rainbow/energy/set/response"
    assert published[0][1].startswith("Error:")


def test_run_service_logs_when_write_response_publish_fails(caplog):
    """Keep polling when the Saved/Error response cannot be published."""

    class BoomPublishMqtt:
        def subscribe(self, topic: str, callback) -> None:
            callback("rainbow/energy/export_limit/set", "42")

        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            raise OSError("broker down")

    with caplog.at_level(logging.ERROR):
        run_service(
            reader=FakeReader(values=(85,)),
            profile=_profile_with_write(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
            accept_writes=True,
            mqtt_client=BoomPublishMqtt(),
            topic_prefix="rainbow/energy",
        )

    assert "write response publish failed" in caplog.text


def test_publish_write_response_skips_without_mqtt():
    """Do nothing when the write-response helpers lack a broker or prefix."""
    _publish_write_response(None, "rainbow/energy", "Saved")
    _publish_write_response(object(), None, "Saved")  # type: ignore[arg-type]


def test_run_service_expands_all_keys_to_readable_registers(caplog):
    """When all_keys is set, poll every access=read register from the profile."""
    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="battery_soc",
                name="Battery SOC",
                address=184,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="%",
                access="read",
                count=1,
            ),
            RegisterDefinition(
                key="grid_power",
                name="Grid Power",
                address=185,
                function="holding",
                data_type="int16",
                scale=1.0,
                unit="W",
                access="read",
                count=1,
            ),
            RegisterDefinition(
                key="export_limit",
                name="Export Limit",
                address=200,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="W",
                access="write",
                count=1,
            ),
        ),
    )
    reader = FakeReader(values=(85, 85))

    with caplog.at_level(logging.INFO):
        run_service(
            reader=reader,
            profile=profile,
            keys=(),
            all_keys=True,
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
        )

    assert "battery_soc=85.0 %" in caplog.text
    assert "grid_power=" in caplog.text
    assert "export_limit" not in caplog.text


def test_run_service_publishes_measurements_each_tick():
    """Hand each successful poll to the measurement publisher."""
    published: list[tuple[str, str]] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload))

        def close(self) -> None:
            return None

    run_service(
        reader=FakeReader(values=(85,)),
        profile=_profile(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=2,
        publisher=MeasurementPublisher(client=FakeMqtt(), topic_prefix="rainbow/energy"),
    )

    assert published == [
        ("rainbow/energy/battery_soc", "85.0"),
        ("rainbow/energy/battery_soc", "85.0"),
    ]


def test_run_service_publishes_discovery_once_at_start():
    """Publish Home Assistant discovery once before the poll loop when enabled."""
    published: list[tuple[str, str, bool]] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload, retain))

    run_service(
        reader=FakeReader(values=(85,)),
        profile=_profile(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=2,
        publisher=MeasurementPublisher(
            client=FakeMqtt(),
            topic_prefix="rainbow/energy",
            device_id="inverter-1",
            ha_discovery=True,
        ),
    )

    discovery = [item for item in published if item[0].endswith("/config")]
    assert len(discovery) == 1
    assert discovery[0][0] == "homeassistant/sensor/inverter-1/battery_soc/config"
    assert discovery[0][2] is True
    assert published[0] == discovery[0]
    assert [item[:2] for item in published[1:]] == [
        ("rainbow/energy/battery_soc", "85.0"),
        ("rainbow/energy/battery_soc", "85.0"),
    ]


def test_run_service_republishes_discovery_on_mqtt_reconnect():
    """Republish HA discovery when the MQTT client reports reconnect."""
    published: list[str] = []
    hooks: list = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append(topic)

        def on_connect(self, hook) -> None:
            hooks.append(hook)

    mqtt = FakeMqtt()
    run_service(
        reader=FakeReader(values=(85,)),
        profile=_profile(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        publisher=MeasurementPublisher(
            client=mqtt,
            topic_prefix="rainbow/energy",
            device_id="inverter-1",
            ha_discovery=True,
        ),
        mqtt_client=mqtt,
        topic_prefix="rainbow/energy",
    )

    discovery_topic = "homeassistant/sensor/inverter-1/battery_soc/config"
    assert published.count(discovery_topic) == 1
    assert len(hooks) == 1
    hooks[0]()
    assert published.count(discovery_topic) == 2


def test_run_service_publishes_control_discovery_when_accept_writes():
    """Publish switch/number/select discovery when ha_discovery and accept_writes."""
    published: list[str] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append(topic)

        def subscribe(self, topic: str, callback) -> None:
            return None

    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="battery_soc",
                name="Battery SOC",
                address=184,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="%",
                access="read",
                count=1,
            ),
            RegisterDefinition(
                key="grid_charge_enabled",
                name="Grid Charge Enabled",
                address=232,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="",
                access="write",
                count=1,
                binary=True,
                bitmask=0x1,
            ),
            RegisterDefinition(
                key="export_limit",
                name="Export Limit",
                address=200,
                function="holding",
                data_type="uint16",
                scale=1.0,
                unit="W",
                access="write",
                count=1,
            ),
        ),
    )

    run_service(
        reader=FakeReader(values=(85,)),
        profile=profile,
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        accept_writes=True,
        mqtt_client=FakeMqtt(),
        topic_prefix="rainbow/energy",
        publisher=MeasurementPublisher(
            client=FakeMqtt(),
            topic_prefix="rainbow/energy",
            device_id="inverter-1",
            ha_discovery=True,
        ),
    )

    config_topics = [topic for topic in published if topic.endswith("/config")]
    assert config_topics == [
        "homeassistant/sensor/inverter-1/battery_soc/config",
        "homeassistant/switch/inverter-1/grid_charge_enabled/config",
        "homeassistant/number/inverter-1/export_limit/config",
    ]


def test_run_service_skips_control_discovery_without_accept_writes():
    """Do not publish control discovery when accept_writes is false."""
    published: list[str] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append(topic)

    run_service(
        reader=FakeReader(values=(85,)),
        profile=_profile_with_write(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        accept_writes=False,
        publisher=MeasurementPublisher(
            client=FakeMqtt(),
            topic_prefix="rainbow/energy",
            device_id="inverter-1",
            ha_discovery=True,
        ),
    )

    config_topics = [topic for topic in published if topic.endswith("/config")]
    assert config_topics == ["homeassistant/sensor/inverter-1/battery_soc/config"]


def test_run_service_continues_when_publish_fails(caplog):
    """Log publish failures and keep polling on later ticks."""
    reader = FakeReader(values=(85,))

    class BoomMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            raise OSError("broker unavailable")

    with caplog.at_level(logging.ERROR):
        run_service(
            reader=reader,
            profile=_profile(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=2,
            publisher=MeasurementPublisher(
                client=BoomMqtt(),
                topic_prefix="rainbow/energy",
            ),
        )

    assert reader.reads == 2
    assert "publish failed" in caplog.text


def test_run_service_continues_when_discovery_publish_fails(caplog):
    """Log discovery publish failures and still run the poll loop."""
    reader = FakeReader(values=(85,))

    class BoomMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            if topic.endswith("/config"):
                raise OSError("broker unavailable")

    with caplog.at_level(logging.ERROR):
        run_service(
            reader=reader,
            profile=_profile(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
            publisher=MeasurementPublisher(
                client=BoomMqtt(),
                topic_prefix="rainbow/energy",
                device_id="inverter-1",
                ha_discovery=True,
            ),
        )

    assert reader.reads == 1
    assert "discovery publish failed" in caplog.text


def test_run_service_warns_when_discovery_enabled_without_device_id(caplog):
    """Warn when ha_discovery is enabled but device_id is missing."""
    published: list[tuple[str, str, bool]] = []

    class FakeMqtt:
        def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
            published.append((topic, payload, retain))

    with caplog.at_level(logging.WARNING):
        run_service(
            reader=FakeReader(values=(85,)),
            profile=_profile(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
            publisher=MeasurementPublisher(
                client=FakeMqtt(),
                topic_prefix="rainbow/energy",
                ha_discovery=True,
            ),
        )

    assert "device_id" in caplog.text
    assert not any(topic.endswith("/config") for topic, _payload, _retain in published)


def test_run_service_warns_once_for_unknown_keys(caplog):
    """Warn for keys missing from the profile and still poll known keys."""
    reader = FakeReader(values=(85,))

    with caplog.at_level(logging.WARNING):
        run_service(
            reader=reader,
            profile=_profile(),
            keys=("battery_soc", "not_a_real_key"),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
        )

    assert "not_a_real_key" in caplog.text
    assert "unknown key" in caplog.text
    assert reader.reads == 1


def test_run_service_stops_when_all_keys_are_unknown(caplog):
    """Stop without polling when every configured key is missing from the profile."""
    reader = FakeReader(values=(85,))

    with caplog.at_level(logging.ERROR):
        run_service(
            reader=reader,
            profile=_profile(),
            keys=("not_a_real_key",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
        )

    assert "no known keys" in caplog.text
    assert reader.reads == 0


def test_run_service_stops_on_interrupt():
    """Stop cleanly when a tick sleep raises KeyboardInterrupt."""
    ticks: list[float] = []

    def sleep(seconds: float) -> None:
        ticks.append(seconds)
        raise KeyboardInterrupt

    run_service(
        reader=FakeReader(),
        profile=_profile(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=sleep,
    )

    assert ticks == [0.5]


def test_run_service_logs_poll_errors_and_continues(caplog):
    """Log ClientError from a failed poll and keep the service running."""

    class FailingReader(FakeReader):
        def read_holding_registers(self, start_address: int, count: int) -> RegisterData:
            self.reads += 1
            raise RegisterReadError("modbus unavailable")

    reader = FailingReader()

    with caplog.at_level(logging.ERROR):
        run_service(
            reader=reader,
            profile=_profile(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=2,
        )

    assert reader.reads == 2
    assert "poll failed" in caplog.text
    assert "modbus unavailable" in caplog.text


def test_configure_logging_uses_basic_config_without_handlers():
    """Install a root handler when logging has not been configured yet."""
    root = logging.getLogger()
    saved = list(root.handlers)
    for handler in saved:
        root.removeHandler(handler)
    try:
        configure_logging("WARNING")
        assert root.handlers
        assert root.level == logging.WARNING
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in saved:
            root.addHandler(handler)


def test_main_runs_service_from_config(monkeypatch):
    """Open Modbus from --config and hand settings to run_service."""
    opened: dict = {}
    ran: dict = {}
    mqtt: dict = {}
    shared: dict = {}

    class FakePymodbusClient:
        def __init__(self, **kwargs):
            shared["kwargs"] = kwargs

        def connect(self):
            shared["connected"] = True
            return True

        def close(self):
            shared["closed"] = True

    class FakeMqtt:
        def publish(self, topic, payload, *, retain=False):
            return None

        def close(self):
            mqtt["closed"] = True

    def fake_tcp(*, host, port=502, device_id=1, client=None):
        opened.update(host=host, port=port, device_id=device_id, client=client)
        return FakeReader()

    def fake_connect_mqtt_client(**kwargs):
        mqtt["connect"] = kwargs
        return FakeMqtt()

    def fake_run_service(**kwargs):
        ran.update(kwargs)

    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.ModbusTcpClient",
        FakePymodbusClient,
    )
    monkeypatch.setattr("rainbow_energy_publisher.cli.ModbusReader.tcp", fake_tcp)
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.connect_mqtt_client",
        fake_connect_mqtt_client,
    )
    monkeypatch.setattr("rainbow_energy_publisher.cli.run_service", fake_run_service)

    example = Path(__file__).resolve().parents[1] / "config.yaml.example"
    assert main(["--config", str(example)]) == 0
    assert shared["connected"] is True
    assert shared["closed"] is True
    assert opened["host"] == "modbus-gateway.example"
    assert opened["port"] == 502
    assert opened["device_id"] == 1
    assert opened["client"] is not None
    assert mqtt["connect"] == {
        "host": "mqtt.example",
        "port": 1883,
        "username": None,
        "password": None,
    }
    assert mqtt["closed"] is True
    assert ran["keys"] == (
        "battery_soc",
        "battery_voltage",
        "battery_power",
        "pv_power",
        "load_power",
        "grid_power",
    )
    assert ran["interval"] == 5.0
    assert ran["log_level"] == "INFO"
    assert ran["all_keys"] is False
    assert ran["profile"].model == "SYNK-8K-SG05LP1"
    assert ran["accept_writes"] is False
    assert ran["mqtt_client"] is not None
    assert len(ran["inverters"]) == 1
    assert ran["inverters"][0].topic_prefix == "rainbow/inverter_1"
    assert ran["inverters"][0].publisher is not None
    assert ran["inverters"][0].publisher._retain is True
    assert ran["inverters"][0].publisher.ha_discovery is False
    assert ran["inverters"][0].publisher._device_id == "inverter_1"
    assert ran["totals_publisher"] is not None
    assert ran["totals_publisher"]._topic_prefix == "rainbow/total"
    assert ran["totals_publisher"]._device_id == "total"


def test_main_reports_config_errors(tmp_path, capsys):
    """Exit non-zero when the config file cannot be loaded."""
    path = tmp_path / "missing.yaml"
    assert main(["--config", str(path)]) == 2
    assert "config error" in capsys.readouterr().err


def test_main_reports_mqtt_connect_errors(monkeypatch, tmp_path, capsys):
    """Exit non-zero when the MQTT broker cannot be reached."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
interval: 1.0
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
        encoding="utf-8",
    )

    def raise_connection_refused(**_kwargs):
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.connect_mqtt_client",
        raise_connection_refused,
    )

    assert main(["--config", str(config_path)]) == 2
    assert "mqtt error" in capsys.readouterr().err


def test_main_reports_modbus_open_errors(monkeypatch, tmp_path, capsys):
    """Exit non-zero when the Modbus transport cannot be opened."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
interval: 1.0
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
        encoding="utf-8",
    )
    mqtt: dict = {}

    class BoomClient:
        def connect(self):
            return False

        def close(self):
            return None

    class FakeMqtt:
        def publish(self, *args, **kwargs):
            return None

        def close(self):
            mqtt["closed"] = True

    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.ModbusTcpClient",
        lambda **_kwargs: BoomClient(),
    )
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.connect_mqtt_client",
        lambda **_kwargs: FakeMqtt(),
    )

    assert main(["--config", str(config_path)]) == 2
    assert "modbus error" in capsys.readouterr().err
    assert mqtt["closed"] is True


def test_main_reports_modbus_os_errors(monkeypatch, tmp_path, capsys):
    """Exit non-zero when shared client setup raises OSError."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
interval: 1.0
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
        encoding="utf-8",
    )
    mqtt: dict = {}

    class BoomClient:
        def connect(self):
            raise OSError("modbus unreachable")

        def close(self):
            return None

    class FakeMqtt:
        def publish(self, *args, **kwargs):
            return None

        def close(self):
            mqtt["closed"] = True

    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.ModbusTcpClient",
        lambda **_kwargs: BoomClient(),
    )
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.connect_mqtt_client",
        lambda **_kwargs: FakeMqtt(),
    )

    assert main(["--config", str(config_path)]) == 2
    assert "modbus error" in capsys.readouterr().err
    assert mqtt["closed"] is True


def test_main_loads_profile_from_path(monkeypatch, tmp_path):
    """Load a filesystem profile when profile_path is set."""
    profile_file = tmp_path / "device.yaml"
    profile_file.write_text("unused", encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"""
interval: 1.0
profile_path: {profile_file}
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
        encoding="utf-8",
    )
    loaded: dict = {}

    class FakePymodbusClient:
        def connect(self):
            return True

        def close(self):
            return None

    def fake_load_profile(path):
        loaded["path"] = path
        return _profile()

    monkeypatch.setattr("rainbow_energy_publisher.cli.load_profile", fake_load_profile)
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.ModbusTcpClient",
        lambda **_kwargs: FakePymodbusClient(),
    )
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.ModbusReader.tcp",
        lambda **_kwargs: FakeReader(),
    )
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.connect_mqtt_client",
        lambda **_kwargs: type(
            "Mqtt",
            (),
            {"publish": lambda self, *args, **kwargs: None, "close": lambda self: None},
        )(),
    )
    monkeypatch.setattr("rainbow_energy_publisher.cli.run_service", lambda **_kwargs: None)

    assert main(["--config", str(config_path)]) == 0
    assert loaded["path"] == profile_file


def test_main_reports_profile_errors(monkeypatch, tmp_path, capsys):
    """Exit non-zero when the named profile cannot be loaded."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
interval: 1.0
profile: missing_device
keys: [battery_soc]
modbus:
  tcp:
    host: modbus-gateway.example
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
        encoding="utf-8",
    )

    def raise_profile_error(_path):
        raise ProfileError("unknown profile")

    monkeypatch.setattr("rainbow_energy_publisher.cli.load_profile", raise_profile_error)

    assert main(["--config", str(config_path)]) == 2
    assert "profile error" in capsys.readouterr().err


def test_main_opens_usb_serial_reader(monkeypatch, tmp_path):
    """Open a serial reader when modbus.usb is configured."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
interval: 1.0
profile: sunsynk_8k_sg05lp1
keys: [battery_soc]
modbus:
  device_id: 2
  usb:
    port: /dev/ttyUSB0
mqtt:
  host: mqtt.example
  topic_prefix: rainbow/energy
  device_id: inverter_1
""",
        encoding="utf-8",
    )
    opened: dict = {}

    class FakePymodbusClient:
        def __init__(self, **kwargs):
            opened["serial_kwargs"] = kwargs

        def connect(self):
            return True

        def close(self):
            return None

    def fake_serial(*, port, device_id=1, client=None):
        opened.update(port=port, device_id=device_id, client=client)
        return FakeReader()

    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.ModbusSerialClient",
        FakePymodbusClient,
    )
    monkeypatch.setattr("rainbow_energy_publisher.cli.ModbusReader.serial", fake_serial)
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.connect_mqtt_client",
        lambda **_kwargs: type(
            "Mqtt",
            (),
            {"publish": lambda self, *args, **kwargs: None, "close": lambda self: None},
        )(),
    )
    monkeypatch.setattr("rainbow_energy_publisher.cli.run_service", lambda **_kwargs: None)

    assert main(["--config", str(config_path)]) == 0
    assert opened["port"] == "/dev/ttyUSB0"
    assert opened["device_id"] == 2
    assert opened["client"] is not None
    assert opened["serial_kwargs"]["port"] == "/dev/ttyUSB0"


class _RecordingTelemetry:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.fail = False

    def record(self, measurements, *, inverter_id, manufacturer, model):
        if self.fail:
            raise RuntimeError("otel down")
        self.calls.append(
            (inverter_id, tuple(measurement.key for measurement in measurements))
        )

    def shutdown(self) -> None:
        return None


def test_run_service_records_telemetry_for_inverter_readings():
    """Forward numeric poll results to the telemetry sink."""
    telemetry = _RecordingTelemetry()
    run_service(
        reader=FakeReader(values=(85,)),
        profile=_profile(),
        keys=("battery_soc",),
        interval=0.5,
        sleep=lambda _seconds: None,
        iterations=1,
        telemetry=telemetry,
    )

    assert telemetry.calls == [("inverter", ("battery_soc",))]


def test_run_service_continues_when_telemetry_record_fails(caplog):
    """A telemetry error must not stop the poll loop."""
    telemetry = _RecordingTelemetry()
    telemetry.fail = True
    reader = FakeReader(values=(85,))

    with caplog.at_level(logging.ERROR):
        run_service(
            reader=reader,
            profile=_profile(),
            keys=("battery_soc",),
            interval=0.5,
            sleep=lambda _seconds: None,
            iterations=1,
            telemetry=telemetry,
        )

    assert reader.reads == 1
    assert "telemetry export failed" in caplog.text


def test_publish_aggregated_totals_records_site_rollups():
    """Tag site rollups with inverter_id total."""
    telemetry = _RecordingTelemetry()
    profile = DeviceProfile(
        manufacturer="Example",
        model="8K",
        registers=(
            RegisterDefinition(
                key="pv_power",
                name="PV Power",
                address=186,
                function="holding",
                data_type="int16",
                scale=1.0,
                unit="W",
                access="read",
                count=1,
                aggregate="sum",
            ),
        ),
    )

    _publish_aggregated_totals(
        None,
        profile,
        {"pv_power": profile.registers[0]},
        {"pv_power": [100.0, 50.0]},
        telemetry=telemetry,
    )

    assert telemetry.calls == [("total", ("pv_power",))]


def test_main_builds_telemetry_when_otel_enabled(monkeypatch, tmp_path):
    """Construct and shut down an OTLP exporter when otel is enabled."""
    shut_down: list[bool] = []

    class FakeTelemetry:
        def shutdown(self) -> None:
            shut_down.append(True)

    built: list[str] = []

    def fake_build(config):
        built.append(config.endpoint)
        return FakeTelemetry()

    monkeypatch.setattr("rainbow_energy_publisher.cli.build_telemetry", fake_build)
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.ModbusTcpClient",
        type(
            "Client",
            (),
            {
                "__init__": lambda self, **kwargs: None,
                "connect": lambda self: True,
                "close": lambda self: None,
            },
        ),
    )
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.ModbusReader.tcp",
        lambda **kwargs: FakeReader(),
    )
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.connect_mqtt_client",
        lambda **kwargs: type("Mqtt", (), {"close": lambda self: None})(),
    )
    monkeypatch.setattr("rainbow_energy_publisher.cli.run_service", lambda **kwargs: None)
    monkeypatch.setattr(
        "rainbow_energy_publisher.cli.load_profile",
        lambda path: _profile(),
    )

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
interval: 1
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
""",
        encoding="utf-8",
    )

    assert main(["--config", str(config_path)]) == 0
    assert built == ["http://alloy.example:4318"]
    assert shut_down == [True]


def test_publish_aggregated_totals_skips_when_nothing_consumes_them():
    """Do nothing when totals have neither MQTT nor telemetry."""
    profile = _profile()
    _publish_aggregated_totals(
        None,
        profile,
        {"battery_soc": profile.registers[0]},
        {"battery_soc": [1.0]},
    )
