"""Test OpenTelemetry measurement export."""

from rainbow_energy_modbus_client.decode import Measurement

from rainbow_energy_publisher.config import OtelConfig
from rainbow_energy_publisher.telemetry import (
    MEASUREMENT_INSTRUMENT,
    GaugeTelemetry,
    build_otlp_metric_exporter,
    build_telemetry,
)


class _FakeGauge:
    def __init__(self) -> None:
        self.points: list[tuple[float, dict[str, str]]] = []

    def set(self, value: float, attributes: dict[str, str]) -> None:
        self.points.append((value, attributes))


class _FakeMeter:
    def __init__(self) -> None:
        self.gauge = _FakeGauge()

    def create_gauge(self, name: str, *, description: str = "") -> _FakeGauge:
        assert name == MEASUREMENT_INSTRUMENT
        assert description
        return self.gauge


def test_gauge_telemetry_records_numeric_measurements_only():
    """Skip bool and string values; set the gauge for numbers."""
    meter = _FakeMeter()
    closed: list[bool] = []
    telemetry = GaugeTelemetry(meter, shutdown=lambda: closed.append(True))

    telemetry.record(
        (
            Measurement(key="battery_soc", name="Battery SOC", value=85, unit="%"),
            Measurement(key="serial", name="Serial", value="ABC", unit=""),
            Measurement(key="grid_connected", name="Grid", value=True, unit=""),
        ),
        inverter_id="inverter_1",
        manufacturer="Sunsynk",
        model="SYNK-8K",
    )
    telemetry.shutdown()

    assert meter.gauge.points == [
        (
            85.0,
            {
                "key": "battery_soc",
                "unit": "%",
                "inverter_id": "inverter_1",
                "manufacturer": "Sunsynk",
                "model": "SYNK-8K",
            },
        )
    ]
    assert closed == [True]


def test_build_otlp_metric_exporter_appends_http_metrics_path():
    """HTTP OTLP endpoints get the metrics path when omitted."""
    exporter = build_otlp_metric_exporter(
        OtelConfig(
            endpoint="http://alloy.example:4318",
            protocol="http",
            service_name="rainbow-energy-publisher",
        )
    )

    assert exporter._endpoint == "http://alloy.example:4318/v1/metrics"  # noqa: SLF001


def test_build_otlp_metric_exporter_uses_grpc_endpoint():
    """Use the configured endpoint unchanged for gRPC OTLP."""
    exporter = build_otlp_metric_exporter(
        OtelConfig(
            endpoint="alloy.example:4317",
            protocol="grpc",
            service_name="rainbow-energy-publisher",
        )
    )

    assert exporter._endpoint == "alloy.example:4317"  # noqa: SLF001


def test_build_telemetry_records_and_shuts_down():
    """Construct a real OTLP meter provider and shut it down."""
    telemetry = build_telemetry(
        OtelConfig(
            endpoint="http://127.0.0.1:9",
            protocol="http",
            service_name="rainbow-energy-publisher",
        )
    )
    telemetry.record(
        (Measurement(key="pv_power", name="PV", value=1.5, unit="W"),),
        inverter_id="total",
        manufacturer="Sunsynk",
        model="8K",
    )
    telemetry.shutdown()


def test_gauge_telemetry_shutdown_without_provider_is_noop():
    """Allow a gauge with no provider shutdown callback."""
    GaugeTelemetry(_FakeMeter()).shutdown()
