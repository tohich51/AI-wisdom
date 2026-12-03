import importlib.util
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location(
    "coolify_release", Path(__file__).with_name("release.py")
)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class ReleaseTests(TestCase):
    def setUp(self):
        self.path = Path("state.json")
        self.old = {"sha": "a" * 40, "image": "old@sha256:" + "a" * 64}
        self.new = {"sha": "b" * 40, "image": "new@sha256:" + "b" * 64}
        self.state = {"accepted": self.old}
        self.api = Mock()

    @patch.object(release, "write_state")
    def test_ambiguous_enqueue_is_never_repeated(self, write_state):
        self.api.enqueue.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            release.enqueue(self.api, self.path, self.state, "release", self.new)
        self.assertEqual(self.state["pending"]["phase"], "requesting")
        with self.assertRaisesRegex(RuntimeError, "reconcile the Coolify queue"):
            release.reconcile(self.api, {}, self.path, self.state)
        self.api.enqueue.assert_called_once()
        write_state.assert_called_once()

    @patch.object(release, "write_state")
    @patch.object(release, "check_health", side_effect=[False, True])
    def test_failed_public_readback_restores_accepted_artifact(self, verify, write_state):
        self.api.enqueue.side_effect = ["candidate-id", "rollback-id"]
        self.api.wait.return_value = True
        release.enqueue(self.api, self.path, self.state, "release", self.new)
        release.reconcile(self.api, {}, self.path, self.state)
        self.assertEqual(self.state["accepted"], self.old)
        self.assertEqual(self.state["rejected_sha"], self.new["sha"])
        self.assertEqual(self.state["rollback"]["deployment"], "rollback-id")
        self.assertNotIn("pending", self.state)
        self.api.prepare.assert_called_with(self.old)
        self.assertEqual(verify.call_count, 2)
        self.assertEqual(write_state.call_count, 5)

    @patch.object(release, "write_state")
    @patch.object(release, "check_health", return_value=True)
    def test_deployment_id_is_recorded_only_after_verification(self, verify, write_state):
        self.api.enqueue.return_value = "candidate-id"
        self.api.wait.return_value = True
        release.enqueue(self.api, self.path, self.state, "release", self.new)
        self.assertEqual(self.state["accepted"], self.old)
        release.reconcile(self.api, {}, self.path, self.state)
        self.assertEqual(self.state["accepted"], {**self.new, "deployment": "candidate-id"})
        verify.assert_called_once_with({}, self.new, "candidate-id")


if __name__ == "__main__":
    main()
