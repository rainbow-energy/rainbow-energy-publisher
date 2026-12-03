"""Export numeric measurements as OpenTelemetry gauges over OTLP."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Protocol

from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
    OTLPMetricExporter as GrpcMetricExporter,
)
from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
    OTLPMetricExporter as HttpMetricExporter,
)
from opentelemetry.metrics import Meter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from rainbow_energy_modbus_client.decode import Measurement

from rainbow_energy_publisher.config import OtelConfig

MEASUREMENT_INSTRUMENT = "rainbow.inverter.measurement"
METER_NAME = "rainbow.energy"


class TelemetryExporter(Protocol):
    """Sink for numeric inverter measurements."""

    def record(
        self,
        measurements: Sequence[Measurement],
        *,
        inverter_id: str,
        manufacturer: str,
        model: str,
    ) -> None:
        """Record numeric measurements for one inverter or the site total."""

    def shutdown(self) -> None:
        """Flush and release the exporter."""


class GaugeTelemetry:
    """Record measurements on a synchronous OpenTelemetry gauge."""

    def __init__(
        self,
        meter: Meter,
        *,
        shutdown: Callable[[], None] | None = None,
    ) -> None:
        """Bind a meter and optional provider shutdown."""
        self._gauge = meter.create_gauge(
            MEASUREMENT_INSTRUMENT,
            description="Latest numeric inverter measurement",
        )
        self._shutdown = shutdown

    def record(
        self,
        measurements: Sequence[Measurement],
        *,
        inverter_id: str,
        manufacturer: str,
        model: str,
    ) -> None:
        """Set the gauge for each int or float measurement."""
        for measurement in measurements:
            if isinstance(measurement.value, bool) or not isinstance(
                measurement.value, int | float
            ):
                continue
            self._gauge.set(
                float(measurement.value),
                {
                    "key": measurement.key,
                    "unit": measurement.unit,
                    "inverter_id": inverter_id,
                    "manufacturer": manufacturer,
                    "model": model,
                },
            )

    def shutdown(self) -> None:
        """Shut down the meter provider when one was supplied."""
        if self._shutdown is not None:
            self._shutdown()


def build_otlp_metric_exporter(config: OtelConfig) -> HttpMetricExporter | GrpcMetricExporter:
    """Build an OTLP metric exporter for http or grpc."""
    if config.protocol == "grpc":
        return GrpcMetricExporter(endpoint=config.endpoint, insecure=True)
    endpoint = config.endpoint.rstrip("/")
    if not endpoint.endswith("/v1/metrics"):
        endpoint = f"{endpoint}/v1/metrics"
    return HttpMetricExporter(endpoint=endpoint)


def build_telemetry(config: OtelConfig) -> GaugeTelemetry:
    """Create a gauge exporter that pushes OTLP metrics on an interval."""
    reader = PeriodicExportingMetricReader(build_otlp_metric_exporter(config))
    provider = MeterProvider(
        resource=Resource.create({"service.name": config.service_name}),
        metric_readers=[reader],
    )
    return GaugeTelemetry(provider.get_meter(METER_NAME), shutdown=provider.shutdown)
