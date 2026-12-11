"""How /healthz reports a long connection that has lost its socket.

The SDK owns the reconnect loop, so the bridge cannot see the socket. What it
*can* see is the SDK's own lifecycle callbacks, and the arrival of events.
``/healthz`` must not say "everything is fine" while the SDK is retrying.
"""

import unittest

from bridge.ws_client import LongConnectionSource


class CallbackClient:
    """Mimics ``lark-oapi``'s Client, including its reconnect callbacks."""

    def __init__(self):
        self.on_reconnecting = lambda: None
        self.on_reconnected = lambda: None
        self.started = False

    def start(self):
        self.started = True


class PlainClient:
    """An SDK build without reconnect callbacks."""

    def start(self):
        pass


def make_source(client=None, clock=None):
    return LongConnectionSource(
        app_id="cli_x",
        app_secret="secret",
        handler=lambda payload: None,
        client_factory=(lambda: client) if client is not None else None,
        clock=clock or (lambda: 1000.0),
        stale_after=60.0,
    )


class HealthTest(unittest.TestCase):
    def test_nothing_running_is_reported_as_stopped(self):
        state = make_source().state().as_dict(now=1000.0)
        self.assertFalse(state["running"])
        self.assertFalse(state["healthy"])
        self.assertEqual(state["link"], "stopped")
        self.assertFalse(state["stale"])

    def test_started_but_unproven_link_does_not_claim_to_be_up(self):
        source = make_source()
        source._update(running=True, last_start_at=1000.0)
        state = source.state().as_dict(now=1000.0)
        # Starting the SDK is not proof the socket ever came up.
        self.assertFalse(state["healthy"])
        self.assertFalse(state["ever_connected"])
        self.assertIsNone(state["connected"])
        self.assertEqual(state["link"], "unknown")

    def test_proven_link_stays_healthy_when_connected_is_unknown(self):
        source = make_source()
        source._update(running=True, ever_connected=True, connected=None, last_start_at=1000.0)
        state = source.state().as_dict(now=1000.0)
        self.assertTrue(state["healthy"])
        self.assertTrue(state["ever_connected"])

    def test_an_explicit_disconnect_is_unhealthy_even_without_reconnecting(self):
        source = make_source()
        source._update(running=True, ever_connected=True, connected=False, last_start_at=1000.0)
        state = source.state().as_dict(now=1000.0)
        self.assertFalse(state["healthy"])
        self.assertEqual(state["link"], "unknown")

    def test_a_reconnect_callback_flips_health_to_false(self):
        source = make_source()
        source._update(
            running=True,
            connected=True,
            ever_connected=True,
            last_start_at=1000.0,
            last_reconnected_at=1000.0,
        )
        self.assertTrue(source.state().as_dict(now=1000.0)["healthy"])

        source._on_sdk_reconnecting()
        state = source.state().as_dict(now=1000.0)
        self.assertFalse(state["healthy"], "a dropped link must not look healthy")
        self.assertTrue(state["reconnecting"])
        self.assertFalse(state["connected"])
        self.assertEqual(state["link"], "reconnecting")
        self.assertEqual(state["sdk_reconnects"], 1)
        self.assertIn("reconnect", state["last_error"])

    def test_recovery_clears_the_reconnecting_flag(self):
        source = make_source()
        source._update(running=True, last_start_at=1000.0)
        source._on_sdk_reconnecting()
        source._on_sdk_reconnected()

        state = source.state().as_dict(now=1000.0)
        self.assertTrue(state["healthy"])
        self.assertTrue(state["connected"])
        self.assertFalse(state["reconnecting"])
        self.assertEqual(state["link"], "up")
        self.assertEqual(state["last_reconnected_at"], 1000.0)
        self.assertEqual(state["last_error"], "")

    def test_stale_is_computed_from_the_last_event(self):
        source = make_source()
        source._update(running=True, connected=True, last_start_at=1000.0, last_event_at=1000.0)
        self.assertFalse(source.state().as_dict(now=1030.0)["stale"])
        self.assertTrue(source.state().as_dict(now=1100.0)["stale"])
        self.assertEqual(source.state().as_dict(now=1100.0)["seconds_since_event"], 100.0)

    def test_stale_is_not_claimed_right_after_start(self):
        source = make_source()
        source._update(running=True, last_start_at=1000.0)
        self.assertFalse(source.state().as_dict(now=1010.0)["stale"])

    def test_an_event_marks_the_link_up_and_clears_reconnecting(self):
        source = make_source()
        source._update(running=True, last_start_at=1000.0)
        source._on_sdk_reconnecting()
        source.handle_sdk_event(object())

        state = source.state().as_dict(now=1000.0)
        self.assertTrue(state["connected"])
        self.assertFalse(state["reconnecting"])
        self.assertTrue(state["healthy"])
        self.assertEqual(state["last_event_at"], 1000.0)


class CallbackWiringTest(unittest.TestCase):
    def test_reconnect_callbacks_are_subscribed_when_available(self):
        client = CallbackClient()
        source = make_source(client=client)
        built = source._build_client()
        self.assertIs(built, client)
        self.assertTrue(source.state().sdk_callbacks)

        client.on_reconnecting()
        self.assertTrue(source.state().reconnecting)
        client.on_reconnected()
        self.assertFalse(source.state().reconnecting)

    def test_a_build_without_callbacks_is_reported_as_such(self):
        source = make_source(client=PlainClient())
        source._build_client()
        state = source.state().as_dict(now=1000.0)
        self.assertFalse(state["sdk_callbacks"])
        # Without callbacks the only signal left is staleness.
        source._update(running=True, last_start_at=1000.0, last_event_at=1000.0)
        self.assertTrue(source.state().as_dict(now=2000.0)["stale"])


class RunForeverStateTest(unittest.TestCase):
    def test_a_failed_start_leaves_the_link_stopped_and_unproven(self):
        class Boom:
            on_reconnecting = None

            def start(self):
                raise RuntimeError("handshake rejected")

        source = LongConnectionSource(
            app_id="a",
            app_secret="b",
            handler=lambda payload: None,
            client_factory=lambda: Boom(),
            sleep=lambda delay: None,
            clock=lambda: 1000.0,
            stale_after=60.0,
        )

        original = source._update

        def update(**changes):
            original(**changes)
            if source.state().attempts >= 1 and not source.state().running:
                stop.set()

        stop = __import__("threading").Event()
        source._update = update  # type: ignore[assignment]
        source.run_forever(stop)

        state = source.state().as_dict(now=1000.0)
        self.assertFalse(state["running"])
        self.assertFalse(state["healthy"])
        self.assertEqual(state["link"], "stopped")
        self.assertIn("handshake rejected", state["last_error"])


if __name__ == "__main__":
    unittest.main()
