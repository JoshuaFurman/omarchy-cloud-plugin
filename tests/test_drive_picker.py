#!/usr/bin/env python3

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
UI = REPO / "bin" / "omarchy-cloud-ui.sh"
RCLONE_CONFIG_SH = REPO / "bin" / "omarchy-cloud-rclone-config.sh"


# A stand-in for rclone's JSON configuration protocol, replaying the states a
# real `rclone config create <name> onedrive --non-interactive` walks through
# (captured against rclone v1.75.0). The broken drive reproduces Microsoft's
# internal metadata drives: probing its root fails and rclone returns an
# option-less "choose_type" state with the error attached.
FAKE_RCLONE = """#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
with open(os.environ["RCLONE_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")

def arg_after(flag):
    return args[args.index(flag) + 1] if flag in args else None

BROKEN = "b!BROKEN"
GOOD = "GOOD123"

def question(state, name, default, examples=None):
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

def drives():
    if os.environ.get("RCLONE_SINGLE_DRIVE"):
        return [(GOOD, "OneDrive (personal)")]
    return [
        (BROKEN, "ODCMetadataArchive (personal)"),
        (GOOD, "OneDrive (personal)"),
    ]

state = arg_after("--state")
result = arg_after("--result")

if state is None:
    out = question("*oauth-islocal,choose_type,,", "config_is_local", "true",
                   [("true", "Yes"), ("false", "No")])
elif state == "*oauth-islocal,choose_type,,":
    assert result == "true", result
    out = question("choose_type_done", "config_type", "onedrive",
                   [("onedrive", "OneDrive Personal or Business")])
elif state in ("choose_type_done", "choose_type"):
    if state == "choose_type":
        assert result == "", result
        out = question("choose_type_done", "config_type", "onedrive",
                       [("onedrive", "OneDrive Personal or Business")])
    else:
        assert result == "onedrive", result
        out = question("driveid_final", "config_driveid", drives()[0][0],
                       drives())
elif state == "driveid_final":
    if result == BROKEN:
        out = {"State": "choose_type", "Option": None, "Result": "",
               "Error": 'Failed to query root for drive "%s": HTTP error 400'
                        ' (400 Bad Request) returned body: "ObjectHandle is'
                        ' Invalid"' % BROKEN}
    else:
        assert result == GOOD, result
        out = question("driveid_final_end", "config_drive_ok", "true",
                       [("true", "Yes"), ("false", "No")])
elif state == "driveid_final_end":
    assert result == "true", result
    out = {"State": "", "Option": None, "Error": "", "Result": ""}
else:
    raise AssertionError("unexpected state: %r" % state)

print(json.dumps(out))
"""

# gum stand-in: `style` echoes its text; `choose` answers with the label named
# by GUM_CHOOSE_ANSWERS (one per invocation, tracked in a counter file) or
# cancels when the list runs out.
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
sys.exit(0)
"""

HARNESS = f"""#!/bin/bash
set -uo pipefail
source "{UI}"
source "{RCLONE_CONFIG_SH}"
if [[ "${{1:-}}" == "choices" ]]; then
  _cloud_json_drive_choices
  exit $?
fi
run_drive_picker_config "$@"
"""


class DrivePickerTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.fake_bin = self.root / "fake-bin"
        self.fake_bin.mkdir()
        self.rclone_log = self.root / "rclone.log"
        self.env = os.environ.copy()
        self.env.update(
            {
                "PATH": f"{self.fake_bin}{os.pathsep}{self.env['PATH']}",
                "RCLONE_LOG": str(self.rclone_log),
                "GUM_CHOOSE_COUNTER": str(self.root / "gum-counter"),
                "GUM_CHOOSE_ANSWERS": "",
                "TERM": "dumb",
            }
        )
        self.executable("rclone", FAKE_RCLONE)
        self.executable("gum", FAKE_GUM)
        self.harness = self.executable("harness", HARNESS)

    def tearDown(self):
        self.tempdir.cleanup()

    def executable(self, name, source):
        path = self.fake_bin / name
        path.write_text(source, encoding="utf-8")
        path.chmod(0o755)
        return path

    def run_picker(self, *args, env=None):
        return subprocess.run(
            [str(self.harness), *args],
            check=False,
            capture_output=True,
            text=True,
            env=env or self.env,
            timeout=10,
        )

    def rclone_calls(self):
        lines = self.rclone_log.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def submitted(self, state):
        for call in self.rclone_calls():
            if "--state" in call and call[call.index("--state") + 1] == state:
                return call[call.index("--result") + 1]
        return None

    def test_picks_the_drive_the_user_chose(self):
        self.env["GUM_CHOOSE_ANSWERS"] = "OneDrive (personal)"
        result = self.run_picker("probe", "config", "create", "probe", "onedrive")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.submitted("driveid_final"), "GOOD123")
        self.assertEqual(self.submitted("driveid_final_end"), "true")

    def test_failed_probe_reoffers_the_picker(self):
        self.env["GUM_CHOOSE_ANSWERS"] = (
            "ODCMetadataArchive (personal)|OneDrive (personal)"
        )
        result = self.run_picker("probe", "config", "create", "probe", "onedrive")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("ObjectHandle is Invalid", result.stdout)
        submissions = [
            call[call.index("--result") + 1]
            for call in self.rclone_calls()
            if "--state" in call
            and call[call.index("--state") + 1] == "driveid_final"
        ]
        self.assertEqual(submissions, ["b!BROKEN", "GOOD123"])

    def test_single_drive_needs_no_menu(self):
        self.env["RCLONE_SINGLE_DRIVE"] = "1"
        result = self.run_picker("probe", "config", "create", "probe", "onedrive")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.submitted("driveid_final"), "GOOD123")
        self.assertFalse((self.root / "gum-counter").exists(), "gum choose ran")

    def test_cancelling_the_menu_returns_130(self):
        self.env["GUM_CHOOSE_ANSWERS"] = ""
        result = self.run_picker("probe", "config", "create", "probe", "onedrive")
        self.assertEqual(result.returncode, 130, result.stderr + result.stdout)

    def test_duplicate_drive_names_get_ids_appended(self):
        response = json.dumps(
            {
                "Option": {
                    "Examples": [
                        {"Value": "AAA", "Help": "Documents"},
                        {"Value": "BBB", "Help": "Documents"},
                        {"Value": "CCC", "Help": "OneDrive (personal)"},
                    ]
                }
            }
        )
        result = subprocess.run(
            [str(self.harness), "choices"],
            input=response,
            check=False,
            capture_output=True,
            text=True,
            env=self.env,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            [
                "AAA\tDocuments (AAA)",
                "BBB\tDocuments (BBB)",
                "CCC\tOneDrive (personal)",
            ],
        )


if __name__ == "__main__":
    unittest.main()
