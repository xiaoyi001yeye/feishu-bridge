import json
import subprocess
import unittest
from unittest import mock

from bridge.multica import MulticaCliClient, MulticaError


class _Completed:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class MulticaCliClientTest(unittest.TestCase):
    def client(self):
        return MulticaCliClient(
            cli_path="/opt/multica",
            timeout=30,
            url_template="https://multica.test/issues/{id}",
            env={"MULTICA_TOKEN": "t_secret_token_value"},
        )

    def test_parses_issue_and_passes_description_file(self):
        stdout = json.dumps({"id": "abc-1", "identifier": "RJ-42", "title": "t"})
        with mock.patch("bridge.multica.subprocess.run", return_value=_Completed(stdout=stdout)) as run:
            issue = self.client().create_issue("标题", "描述 body", assignee="Mika")

        self.assertEqual(issue.id, "abc-1")
        self.assertEqual(issue.identifier, "RJ-42")
        self.assertEqual(issue.url, "https://multica.test/issues/abc-1")

        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "/opt/multica")
        self.assertEqual(argv[1:3], ["issue", "create"])
        self.assertIn("--title", argv)
        self.assertIn("标题", argv)
        self.assertIn("--assignee", argv)
        self.assertIn("Mika", argv)
        self.assertIn("--output", argv)
        self.assertIn("json", argv)
        self.assertNotIn("描述 body", " ".join(argv), "description must go through a file, not argv")
        self.assertIn("--description-file", argv)
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["env"]["MULTICA_TOKEN"], "t_secret_token_value")
        self.assertFalse(kwargs.get("shell", False))
        self.assertTrue(kwargs["capture_output"])
        self.assertEqual(kwargs["text"], True)

    def test_nested_issue_payload_is_supported(self):
        stdout = json.dumps({"issue": {"id": "abc-2", "identifier": "RJ-43", "url": "https://x/2"}})
        with mock.patch("bridge.multica.subprocess.run", return_value=_Completed(stdout=stdout)):
            issue = self.client().create_issue("t", "d")
        self.assertEqual(issue.identifier, "RJ-43")
        self.assertEqual(issue.url, "https://x/2")

    def test_non_zero_exit_raises_and_redacts(self):
        with mock.patch(
            "bridge.multica.subprocess.run",
            return_value=_Completed(returncode=1, stderr="failed with token t_abcdefghijklmnop"),
        ):
            with self.assertRaises(MulticaError) as ctx:
                self.client().create_issue("t", "d")
        message = str(ctx.exception)
        self.assertIn("exit 1", message)
        self.assertNotIn("t_abcdefghijklmnop", message)

    def test_missing_binary_is_reported(self):
        with mock.patch("bridge.multica.subprocess.run", side_effect=FileNotFoundError()):
            with self.assertRaises(MulticaError) as ctx:
                self.client().create_issue("t", "d")
        self.assertIn("MULTICA_CLI_PATH", str(ctx.exception))

    def test_timeout_is_reported(self):
        with mock.patch(
            "bridge.multica.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="multica", timeout=1),
        ):
            with self.assertRaises(MulticaError) as ctx:
                self.client().create_issue("t", "d")
        self.assertIn("timed out", str(ctx.exception))

    def test_non_json_output_is_reported(self):
        with mock.patch("bridge.multica.subprocess.run", return_value=_Completed(stdout="Created RJ-44")):
            with self.assertRaises(MulticaError) as ctx:
                self.client().create_issue("t", "d")
        self.assertIn("JSON", str(ctx.exception))

    def test_output_without_identifier_is_rejected(self):
        with mock.patch("bridge.multica.subprocess.run", return_value=_Completed(stdout='{"id": "x"}')):
            with self.assertRaises(MulticaError):
                self.client().create_issue("t", "d")


class ChildEnvironmentTest(unittest.TestCase):
    def test_feishu_secrets_never_reach_the_cli_child(self):
        client = MulticaCliClient(
            cli_path="/opt/multica",
            env={
                "PATH": "/usr/bin",
                "HOME": "/home/bridge",
                "LANG": "C.UTF-8",
                "TZ": "Asia/Shanghai",
                "MULTICA_CLI_PATH": "/opt/multica",
                "FEISHU_APP_SECRET": "super-secret",
                "FEISHU_NOTIFY_TOKEN": "notify-secret",
                "UNRELATED": "x",
            },
        )
        stdout = json.dumps({"id": "abc-1", "identifier": "RJ-42"})
        with mock.patch("bridge.multica.subprocess.run", return_value=_Completed(stdout=stdout)) as run:
            client.create_issue("标题", "描述")
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["HOME"], "/home/bridge")
        self.assertEqual(env["MULTICA_CLI_PATH"], "/opt/multica")
        self.assertNotIn("FEISHU_APP_SECRET", env)
        self.assertNotIn("FEISHU_NOTIFY_TOKEN", env)
        self.assertNotIn("UNRELATED", env)



if __name__ == "__main__":
    unittest.main()
