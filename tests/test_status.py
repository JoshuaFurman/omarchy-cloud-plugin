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
    """The config is read through rclone, so encryption stays invisible here.

    Parsing rclone.conf directly used to return zero remotes for an encrypted
    config -- the panel said "No services connected" while the mounts were up.
    """

    DUMP = """{
        "gdrive": {"type": "drive", "token": "{\\"access_token\\":\\"x\\"}"},
        "onedrive": {"type": "onedrive", "token": "{}"},
        "photos": {"type": "iclouddrive", "trust_token": "t"},
        "scratch": {"type": "box"},
        "unmanaged": {"type": "dropbox", "token": "{}"}
    }"""

    def test_dump_refuses_to_prompt_for_a_password(self):
        commands = []

        def fake_run(command, timeout=5):
            commands.append(command)
            return 0, self.DUMP

        with patch.object(status, "run", side_effect=fake_run):
            config = status.dump_config()

        self.assertEqual(
            commands[0], ["rclone", "config", "dump", "--ask-password=false"]
        )
        self.assertIn("gdrive", config)

    def test_dump_returns_none_when_rclone_cannot_read_the_config(self):
        locked = (1, "CRITICAL: unable to decrypt configuration")
        for outcome in (locked, (0, ""), (0, "not json"), (0, "[1, 2]")):
            with self.subTest(outcome=outcome):
                with patch.object(status, "run", return_value=outcome):
                    self.assertIsNone(status.dump_config())

    def test_reads_managed_remotes_from_a_dump(self):
        with patch.object(status, "run", return_value=(0, self.DUMP)):
            config = status.dump_config()

        remotes = status.read_remotes(
            config, {"gdrive", "onedrive", "photos", "scratch"}
        )
        by_name = {r["name"]: r for r in remotes}

        # Unmanaged remotes stay out of the panel entirely.
        self.assertEqual(
            set(by_name), {"gdrive", "onedrive", "photos", "scratch"}
        )
        self.assertEqual(by_name["gdrive"]["label"], "Google Drive")
        self.assertEqual(by_name["scratch"]["label"], "Box")
        self.assertTrue(by_name["gdrive"]["hasAuth"])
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
            "work": {"type": "drive", "token": "{}"},
            "home": {"type": "drive", "token": "{}"},
        }
        labels = {
            r["name"]: r["label"]
            for r in status.read_remotes(config, {"work", "home"})
        }
        self.assertEqual(labels["work"], "Google Drive (work)")
        self.assertEqual(labels["home"], "Google Drive (home)")

    def test_no_remotes_when_the_config_could_not_be_read(self):
        self.assertEqual(status.read_remotes(None, {"gdrive"}), [])

    def test_icloud_cookies_come_from_the_dump(self):
        config = {"photos": {"type": "iclouddrive", "cookies": "session=1"}}
        with patch.object(status, "urllib") as fake_urllib:
            fake_urllib.request.Request.side_effect = RuntimeError("stop here")
            with self.assertRaises(RuntimeError):
                status.icloud_quota("photos", config)
            headers = fake_urllib.request.Request.call_args.kwargs["headers"]
        self.assertEqual(headers["Cookie"], "session=1")

    def test_icloud_quota_is_skipped_without_a_usable_section(self):
        for config in (None, {}, {"photos": {"type": "drive"}},
                       {"photos": {"type": "iclouddrive"}}):
            with self.subTest(config=config):
                self.assertEqual(
                    status.icloud_quota("photos", config), (0, 0, False)
                )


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
