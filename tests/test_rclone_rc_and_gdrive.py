#!/usr/bin/env python3

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
RC_HELPER = REPO / "bin" / "omarchy-cloud-rclone-rc.py"
UI = REPO / "bin" / "omarchy-cloud-ui.sh"
RCLONE_CONFIG_SH = REPO / "bin" / "omarchy-cloud-rclone-config.sh"


FAKE_RC_GDRIVE = """#!/usr/bin/env python3
import json, os, sys

argv = sys.argv[1:]
raw = sys.stdin.read()
entries = [e for e in raw.split("\\0") if e]
params, opts = {}, {}
for item in entries:
    if item.startswith("param:"):
        k, _, v = item[6:].partition("=")
        params[k] = v
    elif item.startswith("opt:"):
        k, _, v = item[4:].partition("=")
        opts[k] = v
    elif item.startswith("opt-bool:"):
        k, _, v = item[9:].partition("=")
        opts[k] = (v.lower() == "true")

with open(os.environ["RC_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"argv": argv, "params": params, "opts": opts}) + "\\n")

def q(state, name, default, examples=None):
    option = {
        "Name": name,
        "Help": name,
        "DefaultStr": default,
        "Required": False,
        "IsPassword": False,
        "Exclusive": examples is not None,
    }
    if examples is not None:
        option["Examples"] = [{"Value": v, "Help": h} for v, h in examples]
    return {"State": state, "Option": option, "Error": "", "Result": ""}

state = opts.get("state")
result = opts.get("result")

if argv[1] == "create" and argv[3] == "drive":
    if "client_id" not in params:
        out = q("client_id_warning", "config_shared_client_id", "false",
                [("true", "Yes"), ("false", "No")])
    else:
        out = q("*oauth-islocal,teamdrive,oauth,", "config_is_local", "true",
                [("true", "Yes"), ("false", "No")])
elif state == "client_id_warning":
    assert result == "true", result
    out = q("*oauth-islocal,teamdrive,oauth,", "config_is_local", "true",
            [("true", "Yes"), ("false", "No")])
elif state == "*oauth-islocal,teamdrive,oauth,":
    assert result == "true", result
    out = q("teamdrive_ok", "config_change_team_drive", "false",
            [("true", "Yes"), ("false", "No")])
elif state == "teamdrive_ok":
    if result == "true":
        out = q("teamdrive_final", "config_team_drive", "TD1",
                [("TD1", "Engineering"), ("TD2", "Design")])
    else:
        out = {"State": "", "Option": None, "Error": "", "Result": ""}
elif state == "teamdrive_final":
    assert result in ("TD1", "TD2"), result
    out = {"State": "", "Option": None, "Error": "", "Result": ""}
elif argv[1] == "create" and argv[3] == "iclouddrive":
    out = q("2fa", "config_2fa", "")
elif state == "2fa":
    out = {"State": "", "Option": None, "Error": "", "Result": ""}
else:
    raise AssertionError(f"unexpected rc call: {argv!r} {state!r} {result!r}")

print(json.dumps(out))
"""

FAKE_GUM = """#!/usr/bin/env python3
import os, sys

cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "style":
    print(" ".join(a for a in sys.argv[2:] if not a.startswith("--")))
    sys.exit(0)
if cmd == "choose":
    answers = [a for a in os.environ.get("GUM_CHOOSE_ANSWERS", "").split("|") if a]
    counter = os.environ["GUM_CHOOSE_COUNTER"]
    n = int(open(counter).read()) if os.path.exists(counter) else 0
    open(counter, "w").write(str(n + 1))
    if n >= len(answers):
        sys.exit(1)
    offered = sys.stdin.read().splitlines()
    assert answers[n] in offered, (answers[n], offered)
    print(answers[n])
    sys.exit(0)
if cmd == "input":
    print(os.environ.get("GUM_INPUT_ANSWER", "123456"))
    sys.exit(0)
sys.exit(0)
"""


class RcloneRcEndToEndTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("rclone"), "rclone not installed")
    def test_creates_and_updates_secrets_over_unix_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "rclone.conf"
            env = os.environ.copy() | {"RCLONE_CONFIG": str(conf)}

            create_input = (
                "param:scope=drive.readonly\0"
                "param:client_id=cid.apps.googleusercontent.com\0"
                "param:client_secret=super-secret-value\0"
                "opt-bool:nonInteractive=true\0"
            )
            res = subprocess.run(
                ["python3", str(RC_HELPER), "--kv", "create", "gd", "drive"],
                input=create_input,
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            body = json.loads(res.stdout)
            self.assertEqual(body["Option"]["Name"], "config_is_local")
            written = conf.read_text(encoding="utf-8")
            self.assertIn("scope = drive.readonly", written)
            self.assertIn("client_secret = super-secret-value", written)

            update_input = (
                "param:client_secret=rotated-secret\0"
                "param:config_refresh_token=false\0"
                "opt-bool:nonInteractive=true\0"
            )
            res2 = subprocess.run(
                ["python3", str(RC_HELPER), "--kv", "update", "gd"],
                input=update_input,
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn("client_secret = rotated-secret", conf.read_text(encoding="utf-8"))


class GoogleDriveAndIcloudDriverTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.work_bin = self.root / "work-bin"
        self.fake_bin = self.root / "fake-bin"
        self.work_bin.mkdir()
        self.fake_bin.mkdir()
        for name in ("omarchy-cloud-ui.sh", "omarchy-cloud-rclone-config.sh"):
            shutil.copy2(REPO / "bin" / name, self.work_bin / name)

        rc_mock = self.work_bin / "omarchy-cloud-rclone-rc.py"
        rc_mock.write_text(FAKE_RC_GDRIVE, encoding="utf-8")
        rc_mock.chmod(0o755)

        gum = self.fake_bin / "gum"
        gum.write_text(FAKE_GUM, encoding="utf-8")
        gum.chmod(0o755)

        self.rc_log = self.root / "rc.log"
        self.env = os.environ.copy() | {
            "PATH": f"{self.fake_bin}{os.pathsep}{os.environ['PATH']}",
            "RC_LOG": str(self.rc_log),
            "GUM_CHOOSE_COUNTER": str(self.root / "gum-counter"),
            "GUM_CHOOSE_ANSWERS": "",
            "TERM": "dumb",
        }
        self.harness = self.work_bin / "harness"
        self.harness.write_text(
            f"""#!/bin/bash
set -uo pipefail
BIN_DIR="{self.work_bin}"
source "$BIN_DIR/omarchy-cloud-ui.sh"
source "$BIN_DIR/omarchy-cloud-rclone-config.sh"
"$@"
""",
            encoding="utf-8",
        )
        self.harness.chmod(0o755)

    def tearDown(self):
        self.tempdir.cleanup()

    def rc_calls(self):
        return [
            json.loads(line)
            for line in self.rc_log.read_text(encoding="utf-8").splitlines()
        ]

    def test_gdrive_shared_drive_selection_and_secret_free_argv(self):
        self.env["GUM_CHOOSE_ANSWERS"] = "A Shared Drive (Team Drive)|Design"
        result = subprocess.run(
            [
                str(self.harness),
                "run_gdrive_config",
                "team",
                "drive.readonly",
                "my-cid",
                "TOP-SECRET-CLIENT",
            ],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        calls = self.rc_calls()
        # Secret passed via stdin params, never in process argv.
        self.assertEqual(calls[0]["params"]["client_secret"], "TOP-SECRET-CLIENT")
        self.assertEqual(calls[0]["params"]["scope"], "drive.readonly")
        for call in calls:
            self.assertNotIn("TOP-SECRET-CLIENT", " ".join(call["argv"]))
        # Shared drive selected.
        final = calls[-1]
        self.assertEqual(final["opts"]["state"], "teamdrive_final")
        self.assertEqual(final["opts"]["result"], "TD2")

    def test_gdrive_my_drive_with_shared_credentials(self):
        self.env["GUM_CHOOSE_ANSWERS"] = "My Drive"
        result = subprocess.run(
            [str(self.harness), "run_gdrive_config", "personal", "drive"],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        calls = self.rc_calls()
        self.assertEqual(calls[1]["opts"]["state"], "client_id_warning")
        self.assertEqual(calls[1]["opts"]["result"], "true")
        self.assertEqual(calls[-1]["opts"]["state"], "teamdrive_ok")
        self.assertEqual(calls[-1]["opts"]["result"], "false")

    def test_icloud_sends_password_and_2fa_over_stdin_never_argv(self):
        self.env["GUM_INPUT_ANSWER"] = "654321"
        result = subprocess.run(
            [
                str(self.harness),
                "run_icloud_config_create",
                "icloud",
                "user@example.com",
                "APPLE-SECRET-PW",
            ],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        calls = self.rc_calls()
        self.assertEqual(calls[0]["params"]["password"], "APPLE-SECRET-PW")
        self.assertTrue(calls[0]["opts"]["obscure"])
        self.assertEqual(calls[1]["opts"]["result"], "654321")
        for call in calls:
            joined = " ".join(call["argv"])
            self.assertNotIn("APPLE-SECRET-PW", joined)
            self.assertNotIn("654321", joined)


class QmlSafetyRegressionTests(unittest.TestCase):
    def test_every_panel_text_element_uses_plain_text(self):
        panel_qml = (REPO / "Panel.qml").read_text(encoding="utf-8")
        text_blocks = list(re.finditer(r"\bText\s*\{", panel_qml))
        self.assertGreater(len(text_blocks), 0)
        for match in text_blocks:
            snippet = panel_qml[match.start() : match.start() + 300]
            self.assertIn(
                "textFormat: Text.PlainText",
                snippet,
                f"Text block near offset {match.start()} missing textFormat: Text.PlainText",
            )

    def test_qml_uses_qualified_commons_color(self):
        for name in ("BarWidget.qml", "Panel.qml"):
            content = (REPO / name).read_text(encoding="utf-8")
            unqualified = re.findall(r"(?<!Commons\.)\bColor\.", content)
            self.assertEqual(
                unqualified,
                [],
                f"{name} contains unqualified Color. references",
            )


if __name__ == "__main__":
    unittest.main()
