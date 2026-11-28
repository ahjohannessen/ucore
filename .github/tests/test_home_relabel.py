from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "ucore" / "system_files" / "minimal" / "usr" / "sbin" / "ucore-home-relabel.sh"
# Labels live in LABELS instead of xattrs. FAIL_STAT=path:n fails the nth
# read of path, relative to $homes. restorecon gives a path the type the
# policy would, unless READ_ONLY=1, where it changes nothing and succeeds as
# libselinux does on a read-only file system; RESTORECON_FAIL=path relabels
# path but exits 1.
MOCKS = r'''
label_type() {
    printf '%s\n' "$1" >> "$READS"
    if [[ "${FAIL_STAT:-}" == "${1#"$homes"/}:$(grep -cxF -- "$1" "$READS")" ]]; then
        return 1
    fi
    printf '%s\n' "${LABELS[$1]}"
}
policy_type() {
    if [[ "$1" == */.ssh || "$1" == */.ssh/* ]]; then
        echo ssh_home_t
    else
        echo user_home_dir_t
    fi
}
restorecon() {
    printf 'restorecon %s\n' "$*"
    local target=${*: -1}
    if [[ "${READ_ONLY:-0}" == 0 ]]; then
        LABELS[$target]="$(policy_type "$target")"
    fi
    [[ "${RESTORECON_FAIL:-}" != "${target#"$homes"/}" ]]
}
systemctl() { printf 'systemctl %s\n' "$*"; return "${SYSTEMCTL_RC:-0}"; }
find() { printf 'find %s\n' "$*"; return "${FIND_RC:-0}"; }
systemd-escape() {
    local name=${*: -1}
    if [[ "$1" == --unescape ]]; then
        name=${name#ucore-home-relabel@}
        printf '%s\n' "${name%.service}" | tr + /
    else
        printf 'ucore-home-relabel@%s.service\n' "$(printf '%s' "$name" | tr / +)"
    fi
}
'''
REPORT = r'''
for key in "${!LABELS[@]}"; do printf 'label %s %s\n' "$key" "${LABELS[$key]}"; done | sort
for marker in "$STATE_DIRECTORY"/*; do
    if [[ -f "$marker" ]]; then
        printf 'marker %s\n' "$(systemd-escape --unescape --path --instance "${marker##*/}")"
    fi
done
exit "$rc"
'''
CLEAN = {
    "": "user_home_dir_t",
    ".ssh/": "ssh_home_t",
    ".ssh/authorized_keys.d/": "ssh_home_t",
    ".ssh/authorized_keys.d/ignition": "ssh_home_t",
}


def broken(*relative):
    return CLEAN | {path: "default_t" for path in relative}


class HomeRelabelTests(unittest.TestCase):
    def run_script(self, homes, command="main", markers=(), state=True, **env):
        """Run command on a tree of homes. Each home maps paths relative to it,
        a directory ending in /, to a label; "link:" labels a symbolic link to
        a default_t file outside the home."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            declare = []
            for name, labels in homes.items():
                home = root / "home" / name
                home.mkdir(parents=True)
                for relative, label in labels.items():
                    path = home / relative.rstrip("/") if relative else home
                    if relative.endswith("/"):
                        path.mkdir(parents=True, exist_ok=True)
                    elif label == "link":
                        target = root / "elsewhere" / relative.replace("/", "_")
                        target.parent.mkdir(exist_ok=True)
                        target.touch()
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.symlink_to(target)
                        declare.append(f'LABELS["{target}"]=default_t')
                        label = "default_t"
                    elif relative:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.touch()
                    declare.append(f'LABELS["{path}"]={label}')
            state_dir = root / "pending"
            if state:
                state_dir.mkdir()
            for name in markers:
                marker_home = str(root / "home" / name).replace("/", "+")
                (state_dir / f"ucore-home-relabel@{marker_home}.service").touch()
            script = (
                f"source {SCRIPT}\nhomes={root / 'home'}\ndeclare -A LABELS\n"
                + "\n".join(declare) + "\n" + MOCKS
                + f"if {command}; then rc=0; else rc=$?; fi\n" + REPORT
            )
            result = subprocess.run(
                ["bash", "-c", script],
                env={"PATH": os.environ["PATH"], "STATE_DIRECTORY": str(state_dir),
                     "READS": str(root / "reads")} | env,
                text=True, capture_output=True,
            )
            out = result.stdout.replace(str(root / "home"), "H")
            return result.returncode, out.replace(str(root), "T"), result.stderr

    def test_correct_labels_are_left_alone(self):
        rc, out, err = self.run_script({"core": CLEAN})
        self.assertEqual(rc, 0, err)
        self.assertNotIn("restorecon", out)
        self.assertNotIn("systemctl", out)
        self.assertNotIn("marker", out)

    def test_only_default_t_login_entries_are_restored(self):
        rc, out, err = self.run_script({"core": broken(
            ".ssh/authorized_keys.d/ignition", ".ssh/config", ".bashrc")})
        self.assertEqual(rc, 0, err)
        restorecons = [line for line in out.splitlines() if line.startswith("restorecon")]
        self.assertEqual(restorecons, ["restorecon -v H/core/.ssh/authorized_keys.d/ignition"])
        self.assertIn("label H/core/.ssh/authorized_keys.d/ignition ssh_home_t", out)
        # The rest of the home is the worker's.
        self.assertIn("label H/core/.ssh/config default_t", out)
        self.assertIn("marker H/core", out)
        self.assertIn("systemctl --no-block start ucore-home-relabel@", out)

    def test_home_directory_is_restored_only_when_default_t(self):
        rc, out, err = self.run_script({"core": broken("")})
        self.assertEqual(rc, 0, err)
        self.assertIn("restorecon -v H/core\n", out)
        self.assertNotIn("-R", out)

    def test_symbolic_links_are_not_followed(self):
        for labels in (
            CLEAN | {".ssh/authorized_keys": "link"},
            {"": "user_home_dir_t", ".ssh": "link"},
            CLEAN | {".ssh/authorized_keys.d/other": "link"},
        ):
            with self.subTest(labels=labels):
                rc, out, err = self.run_script({"core": labels})
                self.assertEqual(rc, 0, err)
                self.assertNotIn("restorecon", out)
                self.assertNotIn("marker", out)

    def test_failed_initial_stat_fails(self):
        rc, out, _ = self.run_script({"core": broken(".ssh/")}, FAIL_STAT="core/.ssh:1")
        self.assertEqual(rc, 1)
        self.assertNotIn("restorecon", out)

    def test_failed_verification_stat_fails(self):
        rc, out, _ = self.run_script({"core": broken(".ssh/")}, FAIL_STAT="core/.ssh:2")
        self.assertEqual(rc, 1)
        self.assertIn("restorecon -v H/core/.ssh\n", out)

    def test_restorecon_failure_fails_after_partial_success(self):
        # The labels change, but restorecon of .ssh exits non-zero.
        rc, out, _ = self.run_script({"core": broken("", ".ssh/")}, RESTORECON_FAIL="core/.ssh")
        self.assertEqual(rc, 1)
        self.assertIn("label H/core user_home_dir_t", out)
        self.assertIn("label H/core/.ssh ssh_home_t", out)

    def test_unchanged_labels_fail_and_stay_pending(self):
        rc, out, err = self.run_script({"core": broken(".ssh/")}, READ_ONLY="1")
        self.assertEqual(rc, 1)
        self.assertIn("still default_t", err)
        self.assertIn("marker H/core", out)

    def test_failed_worker_submission_fails_and_stays_pending(self):
        rc, out, _ = self.run_script({"core": broken(".ssh/")}, SYSTEMCTL_RC="1")
        self.assertEqual(rc, 1)
        self.assertIn("marker H/core", out)

    def test_unrecordable_marker_fails_but_restores_login_entries(self):
        rc, out, _ = self.run_script({"core": broken(".ssh/")}, state=False)
        self.assertEqual(rc, 1)
        self.assertIn("label H/core/.ssh ssh_home_t", out)

    def test_pending_marker_is_started_again(self):
        rc, out, err = self.run_script({"core": CLEAN}, markers=["core"])
        self.assertEqual(rc, 0, err)
        self.assertIn("systemctl --no-block start ucore-home-relabel@", out)
        self.assertIn("marker H/core", out)

    def test_marker_of_vanished_home_is_dropped(self):
        rc, out, err = self.run_script({"core": CLEAN}, markers=["gone"])
        self.assertEqual(rc, 0, err)
        self.assertNotIn("systemctl", out)
        self.assertNotIn("marker", out)

    def test_worker_removes_marker_after_success(self):
        rc, out, err = self.run_script(
            {"core": CLEAN}, command='relabel_rest "$homes/core"', markers=["core"])
        self.assertEqual(rc, 0, err)
        self.assertIn("find H/core -xdev -context *:default_t:* -exec restorecon -v {} +", out)
        self.assertNotIn("marker", out)

    def test_worker_keeps_marker_after_failure(self):
        rc, out, _ = self.run_script(
            {"core": CLEAN}, command='relabel_rest "$homes/core"', markers=["core"],
            FIND_RC="1")
        self.assertEqual(rc, 1)
        self.assertIn("marker H/core", out)

    def test_failing_home_does_not_stop_the_next(self):
        rc, out, _ = self.run_script(
            {"alice": broken(".ssh/"), "bob": broken(".ssh/")}, FAIL_STAT="alice/.ssh:1")
        self.assertEqual(rc, 1)
        self.assertIn("label H/alice/.ssh default_t", out)
        self.assertIn("label H/bob/.ssh ssh_home_t", out)
        self.assertIn("marker H/bob", out)
        self.assertNotIn("marker H/alice", out)

if __name__ == "__main__":
    unittest.main()
