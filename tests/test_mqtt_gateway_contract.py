# -*- coding: utf-8 -*-
"""MQTT 网关接入契约：不依赖 AppState 也能锁定既有行为。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from kitchen.api import METRIC_META
from kitchen.mqtt import MqttGateway, topic_events, topic_telemetry


class FakeIngress:
    def __init__(self, device_id: str = "node-default") -> None:
        self.config = SimpleNamespace(device_id=device_id)
        self.device_id = device_id
        self.frames: list[dict[str, float]] = []
        self.events: list[tuple[str, dict | None]] = []

    def tick(self, metrics):
        self.frames.append(metrics)
        return object()

    def emit(self, kind, body):
        self.events.append((kind, body))
        return {}


class RecordingTransport:
    def __init__(self) -> None:
        self.subscriptions: list[tuple[str, object]] = []
        self.published: list[tuple[str, dict]] = []
        self.closed = False

    def subscribe(self, topic, handler) -> None:
        self.subscriptions.append((topic, handler))

    def publish(self, topic, payload) -> None:
        self.published.append((topic, payload))

    def close(self) -> None:
        self.closed = True


def test_registered_metric_subset_is_forwarded_as_floats():
    from kitchen.mqtt import InprocTransport

    ingress = FakeIngress()
    transport = InprocTransport()
    gateway = MqttGateway(ingress, transport, device_id="node-1")
    gateway.start()

    transport.publish(topic_telemetry("node-1"), {
        "metrics": {"gas_level": 1, "hood_temp": 42.5},
    })

    assert ingress.frames == [{"gas_level": 1.0, "hood_temp": 42.5}]
    assert gateway.stats.snapshot() == {
        "frames_in": 1, "frames_bad": 0, "events_in": 0, "actions_out": 0,
    }


def test_bad_frames_are_counted_and_not_forwarded():
    from kitchen.mqtt import InprocTransport

    ingress = FakeIngress()
    transport = InprocTransport()
    gateway = MqttGateway(ingress, transport, device_id="node-1")
    gateway.start()
    topic = topic_telemetry("node-1")

    for payload in (
        {}, {"metrics": {}}, {"metrics": {"unknown_x": 1}},
        {"metrics": {"gas_level": "0.2"}},
        {"metrics": {"gas_level": 0.2, "unknown_x": 1}},
    ):
        transport.publish(topic, payload)

    assert ingress.frames == []
    assert gateway.stats.snapshot()["frames_bad"] == 5
    assert gateway.stats.snapshot()["frames_in"] == 0


def test_bool_metric_keeps_numeric_compatibility():
    from kitchen.mqtt import InprocTransport

    ingress = FakeIngress()
    transport = InprocTransport()
    gateway = MqttGateway(ingress, transport, device_id="node-1")
    gateway.start()

    transport.publish(topic_telemetry("node-1"), {"metrics": {"flame_a": True}})

    assert ingress.frames == [{"flame_a": 1.0}]
    assert gateway.stats.snapshot()["frames_in"] == 1


def test_event_payload_normalization_and_stats():
    from kitchen.mqtt import InprocTransport

    ingress = FakeIngress()
    transport = InprocTransport()
    gateway = MqttGateway(ingress, transport, device_id="node-1")
    gateway.start()

    transport.publish(topic_events("node-1"), {
        "kind": "rfid", "data": {"card_uid": "04A1"},
    })
    transport.publish(topic_events("node-1"), {
        "kind": "action-ack", "data": ["not", "a", "mapping"],
    })

    assert ingress.events == [
        ("rfid", {"card_uid": "04A1"}), ("action-ack", None),
    ]
    assert gateway.stats.snapshot()["events_in"] == 2


def test_missing_event_kind_is_a_bad_frame():
    from kitchen.mqtt import InprocTransport

    ingress = FakeIngress()
    transport = InprocTransport()
    gateway = MqttGateway(ingress, transport, device_id="node-1")
    gateway.start()

    transport.publish(topic_events("node-1"), {"data": {"card_uid": "04A1"}})

    assert ingress.events == []
    assert gateway.stats.snapshot()["frames_bad"] == 1
    assert gateway.stats.snapshot()["events_in"] == 0


def test_ingress_exceptions_propagate_without_success_stats():
    from kitchen.mqtt import InprocTransport

    class FailingIngress(FakeIngress):
        def tick(self, metrics):
            raise RuntimeError("tick failed")

        def emit(self, kind, body):
            raise RuntimeError("emit failed")

    ingress = FailingIngress()
    transport = InprocTransport()
    gateway = MqttGateway(ingress, transport, device_id="node-1")
    gateway.start()

    with pytest.raises(RuntimeError, match="tick failed"):
        transport.publish(topic_telemetry("node-1"), {"metrics": {"gas_level": 0.2}})
    with pytest.raises(RuntimeError, match="emit failed"):
        transport.publish(topic_events("node-1"), {"kind": "rfid", "data": {}})

    assert gateway.stats.snapshot()["frames_in"] == 0
    assert gateway.stats.snapshot()["events_in"] == 0


def test_default_device_id_subscriptions_use_ingress_identity():
    ingress = FakeIngress("node-default")
    transport = RecordingTransport()
    gateway = MqttGateway(ingress, transport)

    gateway.start()

    assert gateway.device_id == "node-default"
    assert [topic for topic, _ in transport.subscriptions] == [
        topic_telemetry("node-default"), topic_events("node-default"),
    ]


def test_explicit_device_id_and_root_control_all_topics():
    ingress = FakeIngress("node-default")
    transport = RecordingTransport()
    gateway = MqttGateway(ingress, transport, device_id="node-override", root="lab")
    gateway.start()

    gateway.send_action({"action": "gas_valve_close", "channel": "gas",
                         "label": "燃气阀", "state": "closed", "seq": 42})

    assert [topic for topic, _ in transport.subscriptions] == [
        "lab/node-override/telemetry", "lab/node-override/events",
    ]
    assert transport.published == [("lab/node-override/actions", {
        "kind": "action", "action": "gas_valve_close", "channel": "gas",
        "label": "燃气阀", "state": "closed", "seq": 42,
    })]
    assert gateway.stats.snapshot()["actions_out"] == 1


def test_default_action_topic_uses_ingress_identity():
    ingress = FakeIngress("node-default")
    transport = RecordingTransport()
    gateway = MqttGateway(ingress, transport)

    gateway.send_action({"action": "gas_valve_close", "seq": 1})

    assert transport.published == [("kitchen/node-default/actions", {
        "kind": "action", "action": "gas_valve_close", "channel": None,
        "label": None, "state": None, "seq": 1,
    })]


@pytest.mark.parametrize("seq", [None, 0, -1, True, 1.5, 2 ** 32, "1"])
def test_action_without_positive_uint32_seq_is_not_published(seq):
    ingress = FakeIngress("node-default")
    transport = RecordingTransport()
    gateway = MqttGateway(ingress, transport)

    with pytest.raises(ValueError, match="seq"):
        gateway.send_action({"action": "gas_valve_close", "seq": seq})

    assert transport.published == []
    assert gateway.stats.snapshot()["actions_out"] == 0


def test_close_is_forwarded_to_transport():
    transport = RecordingTransport()
    gateway = MqttGateway(FakeIngress(), transport, device_id="node-1")

    gateway.close()

    assert transport.closed is True


def test_metric_metadata_keeps_published_order():
    assert tuple(METRIC_META) == (
        "t", "h", "gas_level", "hood_temp", "sterilize_temp", "fridge_temp",
        "freezer_temp", "sample_temp", "flame_a", "flame_b", "sct_current", "weight_g",
    )


def test_metric_metadata_is_reexported_as_the_same_objects():
    from kitchen.api.state import METRIC_META as state_meta
    from kitchen.api.state import METRIC_ORDER as state_order
    from kitchen.telemetry import METRIC_META as neutral_meta
    from kitchen.telemetry import METRIC_ORDER as neutral_order

    assert state_meta is neutral_meta is METRIC_META
    assert state_order is neutral_order
    assert state_order == tuple(state_meta)
