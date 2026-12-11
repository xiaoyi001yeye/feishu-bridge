import importlib.util
import json
import unittest

from bridge.ws_client import LongConnectionSource, event_to_envelope

HAS_SDK = importlib.util.find_spec("lark_oapi") is not None


def sdk_event(
    *,
    event_id="ev_sdk_1",
    message_id="om_sdk",
    chat_id="oc_chat_one",
    chat_type="group",
    message_type="text",
    content=None,
    sender_type="user",
    open_id="ou_user",
    mentions=None,
):
    """Build a real lark-oapi ``P2ImMessageReceiveV1`` object."""
    from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

    if content is None:
        content = json.dumps({"text": "@_user_1 帮我看下 RJ-120"}, ensure_ascii=False)
    if mentions is None:
        mentions = [{"key": "@_user_1", "name": "小飞", "mentioned_type": "bot", "id": {"open_id": "ou_bot"}}]
    return P2ImMessageReceiveV1(
        {
            "schema": "2.0",
            "header": {
                "event_id": event_id,
                "event_type": "im.message.receive_v1",
                "token": "verify-token",
                "create_time": "1700000000000",
            },
            "event": {
                "sender": {"sender_id": {"open_id": open_id}, "sender_type": sender_type},
                "message": {
                    "message_id": message_id,
                    "chat_id": chat_id,
                    "chat_type": chat_type,
                    "message_type": message_type,
                    "content": content,
                    "mentions": mentions,
                },
            },
        }
    )


class EnvelopeConversionTest(unittest.TestCase):
    @unittest.skipUnless(HAS_SDK, "lark-oapi not installed")
    def test_sdk_event_is_converted_to_the_bridge_envelope(self):
        envelope = event_to_envelope(sdk_event())
        self.assertEqual(envelope["header"]["event_id"], "ev_sdk_1")
        self.assertEqual(envelope["header"]["event_type"], "im.message.receive_v1")
        self.assertEqual(envelope["event"]["sender"]["sender_id"]["open_id"], "ou_user")
        message = envelope["event"]["message"]
        self.assertEqual(message["message_id"], "om_sdk")
        self.assertEqual(message["chat_type"], "group")
        self.assertEqual(message["mentions"][0]["id"]["open_id"], "ou_bot")
        self.assertEqual(message["mentions"][0]["mentioned_type"], "bot")

    def test_conversion_tolerates_missing_objects(self):
        envelope = event_to_envelope(object())
        self.assertEqual(envelope["header"]["event_type"], "im.message.receive_v1")
        self.assertEqual(envelope["event"]["message"]["message_id"], "")


class FakeClient:
    def __init__(self, stop, raise_on_start=None):
        self.stop = stop
        self.raise_on_start = raise_on_start
        self.started = 0

    def start(self):
        self.started += 1
        if self.raise_on_start is not None:
            raise self.raise_on_start
        self.stop.flag = True


class FakeStop:
    """Event stand-in that records waits instead of sleeping."""

    def __init__(self):
        self.flag = False
        self.waits = []

    def is_set(self):
        return self.flag

    def wait(self, delay):
        self.waits.append(delay)
        return self.flag


class ReconnectTest(unittest.TestCase):
    def test_rebuilds_the_client_after_start_failures_with_capped_backoff(self):
        stop = FakeStop()

        class Client(FakeClient):
            def start(self):
                self.started += 1
                raise RuntimeError("handshake rejected")

        target = {"flag": False}

        class BreakingStop(FakeStop):
            def wait(self, delay):
                self.waits.append(delay)
                self.flag = target["flag"]
                return self.flag

        stop = BreakingStop()
        source = LongConnectionSource(
            app_id="cli_x",
            app_secret="secret",
            handler=lambda payload: None,
            client_factory=lambda: Client(stop),
            backoff_initial=1.0,
            backoff_max=30.0,
        )

        original_update = source._update

        def update(**changes):
            original_update(**changes)
            if source.state().attempts >= 3:
                target["flag"] = True
                stop.flag = True

        source._update = update  # type: ignore[assignment]
        source.run_forever(stop)

        self.assertEqual(stop.waits[:2], [1.0, 2.0])
        self.assertEqual(source.state().attempts, 3)
        self.assertGreaterEqual(source.state().reconnects, 2)
        self.assertFalse(source.state().running)
        self.assertIn("handshake rejected", source.state().last_error)

    def test_backoff_is_capped(self):
        source = LongConnectionSource(app_id="a", app_secret="b", handler=lambda p: None)
        self.assertEqual(source._backoff(1), 1.0)
        self.assertEqual(source._backoff(2), 2.0)
        self.assertEqual(source._backoff(10), 30.0)

    def test_returns_once_stop_is_set(self):
        stop = FakeStop()
        source = LongConnectionSource(
            app_id="a",
            app_secret="b",
            handler=lambda p: None,
            client_factory=lambda: FakeClient(stop),
        )
        source.run_forever(stop)
        self.assertTrue(stop.is_set())
        self.assertFalse(source.state().running)

    @unittest.skipUnless(HAS_SDK, "lark-oapi not installed")
    def test_handler_exception_does_not_escape_the_sdk_callback(self):
        def boom(payload):
            raise ValueError("handler bug")

        source = LongConnectionSource(app_id="a", app_secret="b", handler=boom)
        source.handle_sdk_event(sdk_event())  # must not raise
        self.assertGreater(source.state().last_event_at, 0)


class SdkRegistrationTest(unittest.TestCase):
    @unittest.skipUnless(HAS_SDK, "lark-oapi not installed")
    def test_im_message_receive_v1_is_registered_and_dispatches(self):
        received = []
        source = LongConnectionSource(app_id="a", app_secret="b", handler=received.append)
        dispatcher = source.build_event_dispatcher()
        key = "p2.im.message.receive_v1"
        self.assertIn(key, dispatcher._processorMap)
        # Exercise the SDK's own processor -> our callback path.
        dispatcher._processorMap[key].do(sdk_event())
        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["event"]["message"]["message_id"], "om_sdk")


if __name__ == "__main__":
    unittest.main()
