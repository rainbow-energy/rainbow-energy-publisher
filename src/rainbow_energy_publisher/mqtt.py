"""MQTT broker connection helpers."""

from __future__ import annotations

from collections.abc import Callable

import paho.mqtt.client as mqtt

MessageCallback = Callable[[str, str], None]
ConnectHook = Callable[[], None]


class MqttClient:
    """Library-backed MQTT client used by the measurement publisher."""

    def __init__(self, client: mqtt.Client) -> None:
        """Wrap a client and restore subscriptions after reconnect."""
        self._client = client
        self._subscriptions: list[tuple[str, MessageCallback]] = []
        self._connect_hooks: list[ConnectHook] = []
        self._client.on_connect = self._handle_connect

    def publish(self, topic: str, payload: str, *, retain: bool = False) -> None:
        """Publish one message to a topic."""
        self._client.publish(topic, payload, retain=retain)

    def subscribe(self, topic: str, callback: MessageCallback) -> None:
        """Subscribe to *topic* and invoke *callback(topic, payload)* on messages."""

        def _on_message(_client: object, _userdata: object, message: object) -> None:
            topic_text = str(getattr(message, "topic"))
            raw = getattr(message, "payload")
            if isinstance(raw, bytes):
                payload = raw.decode("utf-8", errors="replace")
            else:
                payload = str(raw)
            callback(topic_text, payload)

        self._subscriptions.append((topic, callback))
        self._client.message_callback_add(topic, _on_message)
        self._client.subscribe(topic)

    def on_connect(self, hook: ConnectHook) -> None:
        """Register a callback to run after each successful (re)connect."""
        self._connect_hooks.append(hook)

    def _handle_connect(
        self,
        client: mqtt.Client,
        _userdata: object,
        _flags: object,
        _reason_code: object,
        _properties: object = None,
    ) -> None:
        """Re-subscribe and run hooks after connect or automatic reconnect."""
        for topic, _callback in self._subscriptions:
            client.subscribe(topic)
        for hook in self._connect_hooks:
            hook()

    def close(self) -> None:
        """Stop the network loop and disconnect."""
        self._client.loop_stop()
        self._client.disconnect()


def connect_mqtt_client(
    *,
    host: str,
    port: int = 1883,
    username: str | None = None,
    password: str | None = None,
) -> MqttClient:
    """Connect to an MQTT broker and return a publisher-ready client.

    The underlying paho client reconnects automatically if the broker
    connection drops while the network loop is running. Tracked subscriptions
    and on_connect hooks are restored after each reconnect.
    """
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        reconnect_on_failure=True,
    )
    client.reconnect_delay_set(min_delay=1, max_delay=120)
    if username is not None:
        client.username_pw_set(username, password)
    wrapped = MqttClient(client)
    client.connect(host, port)
    client.loop_start()
    return wrapped
