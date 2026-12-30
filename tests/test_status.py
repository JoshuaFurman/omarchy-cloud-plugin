#!/usr/bin/env python3

import importlib.util
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import mock_open, patch


STATUS_PATH = Path(__file__).resolve().parents[1] / "bin" / "omarchy-cloud-status"
LOADER = SourceFileLoader("omarchy_cloud_status", str(STATUS_PATH))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
status = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(status)


class FailedMountStatusTests(unittest.TestCase):
    def test_reads_failure_from_selected_legacy_unit(self):
        systemctl_output = """\
Id=omarchy-cloud-mount@gdrive.service
ActiveState=inactive
UnitFileState=disabled

Id=rclone-mount@gdrive.service
ActiveState=failed
UnitFileState=enabled
"""
        commands = []

        def fake_run(command, timeout=5):
            commands.append(command)
            if command[0] == "systemctl":
                return 0, systemctl_output
            if command[0] == "journalctl":
                return 0, "ERROR : mount failed"
            self.fail(f"unexpected command: {command}")

        with patch.object(status, "run", side_effect=fake_run):
            unit = status.unit_states(["gdrive"])["gdrive"]
            detail = status.last_failure(unit["unit"])

        self.assertEqual(unit["active"], "failed")
        self.assertEqual(unit["unit"], "rclone-mount@gdrive.service")
        self.assertEqual(detail, "ERROR : mount failed")
        self.assertEqual(
            commands[1][0:5],
            [
                "journalctl",
                "--user",
                "-u",
                "rclone-mount@gdrive.service",
                "-n",
            ],
        )


class ExpiredSignInTests(unittest.TestCase):
    ICLOUD_421 = (
        'ERROR : IO error: HTTP error 421 (421 Misdirected Request) returned body: '
        '"{\\"reason\\":\\"Invalid global session\\",\\"error\\":2}"'
    )

    def test_reads_invocation_id(self):
        out = "Id=omarchy-cloud-mount@icloud.service\nActiveState=active\nUnitFileState=enabled\nInvocationID=abc123\n"
        with patch.object(status, "run", return_value=(0, out)):
            unit = status.unit_states(["icloud"])["icloud"]
        self.assertEqual(unit["invocation"], "abc123")

    def test_icloud_invalid_session_in_current_run_is_expired(self):
        commands = []

        def fake_run(command, timeout=5):
            commands.append(command)
            return 0, self.ICLOUD_421

        with patch.object(status, "run", side_effect=fake_run):
            self.assertTrue(status.sign_in_expired({"invocation": "abc123"}))
        self.assertIn("_SYSTEMD_INVOCATION_ID=abc123", commands[0])

    def test_oauth_invalid_grant_is_expired(self):
        with patch.object(status, "run", return_value=(0, 'ERROR : couldn\'t fetch token: invalid_grant')):
            self.assertTrue(status.sign_in_expired({"invocation": "abc123"}))

    def test_other_errors_are_not_expired(self):
        with patch.object(status, "run", return_value=(0, "ERROR : vfs cache: failed to upload")):
            self.assertFalse(status.sign_in_expired({"invocation": "abc123"}))

    def test_no_invocation_skips_the_journal(self):
        with patch.object(status, "run", side_effect=AssertionError("journal read")):
            self.assertFalse(status.sign_in_expired({"invocation": ""}))
            self.assertFalse(status.sign_in_expired({}))
            self.assertFalse(status.sign_in_expired({"invocation": "not-hex;rm -rf"}))


class MountInfoTests(unittest.TestCase):
    def test_preserves_utf8_and_decodes_only_kernel_octal_escapes(self):
        mountinfo = (
            "36 29 0:42 / /tmp/Café/My\\040Drive rw,nosuid,nodev "
            "- fuse.rclone gdrive: rw\n"
        )

        with patch("builtins.open", mock_open(read_data=mountinfo)):
            paths = status.mounted_paths()

        self.assertEqual(paths, {"/tmp/Café/My Drive"})


class ConfigReadingTests(unittest.TestCase):
    """The config is read through `rclone config redacted`, so encryption stays
    invisible here and no secrets ever enter the status script on routine polls.
    """

    REDACTED = """\
[gdrive]
type = drive
token = XXX

[onedrive]
type = onedrive
token = XXX
drive_id = XXX

[onedrive_incomplete]
type = onedrive
token = XXX

[photos]
type = iclouddrive
trust_token = XXX

[scratch]
type = box

[unmanaged]
type = dropbox
token = XXX
### Double check the config for sensitive info before posting publicly
"""

    def test_redacted_refuses_to_prompt_for_a_password(self):
        commands = []

        def fake_run(command, timeout=5):
            commands.append(command)
            return 0, self.REDACTED

        with patch.object(status, "run", side_effect=fake_run):
            config = status.read_redacted_config()

        self.assertEqual(
            commands[0], ["rclone", "config", "redacted", "--ask-password=false"]
        )
        self.assertIn("gdrive", config)
        self.assertEqual(config["gdrive"]["token"], "XXX")

    def test_redacted_handles_locked_empty_and_malformed_outputs(self):
        locked = (1, "CRITICAL: unable to decrypt configuration")
        for outcome in (locked, (0, "not valid ini without section")):
            with self.subTest(outcome=outcome):
                with patch.object(status, "run", return_value=outcome):
                    self.assertIsNone(status.read_redacted_config())

        for empty_out in ("", "; empty config\n### Double check\n"):
            with self.subTest(empty_out=empty_out):
                with patch.object(status, "run", return_value=(0, empty_out)):
                    self.assertEqual(status.read_redacted_config(), {})

    def test_reads_managed_remotes_from_redacted_config(self):
        with patch.object(status, "run", return_value=(0, self.REDACTED)):
            config = status.read_redacted_config()

        remotes = status.read_remotes(
            config, {"gdrive", "onedrive", "onedrive_incomplete", "photos", "scratch"}
        )
        by_name = {r["name"]: r for r in remotes}

        # Unmanaged remotes stay out of the panel entirely.
        self.assertEqual(
            set(by_name),
            {"gdrive", "onedrive", "onedrive_incomplete", "photos", "scratch"},
        )
        self.assertEqual(by_name["gdrive"]["label"], "Google Drive")
        self.assertEqual(by_name["scratch"]["label"], "Box")
        self.assertTrue(by_name["gdrive"]["hasAuth"])
        self.assertTrue(by_name["onedrive"]["hasAuth"])
        # OneDrive without drive_id is not usable even if it has an OAuth token.
        self.assertFalse(by_name["onedrive_incomplete"]["hasAuth"])
        # iCloud authenticates with a trust token rather than `token`.
        self.assertTrue(by_name["photos"]["hasAuth"])
        # A remote that never finished signing in must not look connected.
        self.assertFalse(by_name["scratch"]["hasAuth"])
        # Secrets never leave this function.
        for remote in remotes:
            self.assertEqual(
                set(remote), {"name", "type", "label", "hasAuth"}
            )

    def test_two_accounts_on_one_provider_stay_distinguishable(self):
        config = {
            "work": {"type": "drive", "token": "XXX"},
            "home": {"type": "drive", "token": "XXX"},
        }
        labels = {
            r["name"]: r["label"]
            for r in status.read_remotes(config, {"work", "home"})
        }
        self.assertEqual(labels["work"], "Google Drive (work)")
        self.assertEqual(labels["home"], "Google Drive (home)")

    def test_no_remotes_when_the_config_could_not_be_read(self):
        self.assertEqual(status.read_remotes(None, {"gdrive"}), [])

    def test_icloud_cookies_come_from_single_remote_show(self):
        commands = []

        def fake_run(command, timeout=5):
            commands.append(command)
            return 0, "[photos]\ntype = iclouddrive\ncookies = session=1\n"

        with patch.object(status, "run", side_effect=fake_run), \
             patch.object(status, "urllib") as fake_urllib:
            fake_urllib.request.Request.side_effect = RuntimeError("stop here")
            with self.assertRaises(RuntimeError):
                status.icloud_quota("photos")
            headers = fake_urllib.request.Request.call_args.kwargs["headers"]

        self.assertEqual(
            commands[0], ["rclone", "config", "show", "photos", "--ask-password=false"]
        )
        self.assertEqual(headers["Cookie"], "session=1")

    def test_icloud_quota_is_skipped_without_a_usable_section(self):
        for outcome in (
            (1, ""),
            (0, ""),
            (0, "[photos]\ntype = drive\n"),
            (0, "[photos]\ntype = iclouddrive\n"),
        ):
            with self.subTest(outcome=outcome):
                with patch.object(status, "run", return_value=outcome):
                    self.assertEqual(status.icloud_quota("photos"), (0, 0, False))

    def test_icloud_quota_rejects_oversized_response(self):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, n):
                return b"x" * n

        with patch.object(
            status,
            "run",
            return_value=(0, "[photos]\ntype = iclouddrive\ncookies = session=1\n"),
        ), patch.object(status.urllib.request, "urlopen", return_value=FakeResp()):
            self.assertEqual(status.icloud_quota("photos"), (0, 0, False))


class EncryptedConfigDetectionTests(unittest.TestCase):
    """Only used to explain a failed dump, so it must not guess."""

    def write(self, text):
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".conf", delete=False, encoding="utf-8"
        )
        with handle:
            handle.write(text)
        path = Path(handle.name)
        self.addCleanup(path.unlink)
        return path

    def test_detects_an_encrypted_config(self):
        path = self.write(
            "# Encrypted rclone configuration File\n\nRCLONE_ENCRYPT_V0:\nAAAA\n"
        )
        self.assertTrue(status.config_encrypted(path))

    def test_plain_config_is_not_encrypted(self):
        path = self.write("# comment\n\n[gdrive]\ntype = drive\n")
        self.assertFalse(status.config_encrypted(path))

    def test_missing_config_is_not_encrypted(self):
        self.assertFalse(status.config_encrypted(Path("/nonexistent/rclone.conf")))


if __name__ == "__main__":
    unittest.main()
