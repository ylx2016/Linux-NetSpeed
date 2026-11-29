#!/usr/bin/env python3
"""Exercise the XanMod installer without root, networking, APT, or a bootloader.

Only the installer function is loaded. Its system paths are redirected into a
temporary directory and the commands that download or install software are
replaced by shell functions. Run with: python3 tests/test_xanmod_install.py
"""

import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]

COMMAND_STUBS = r"""
pre_install_check() { printf 'preflight\n' >> "$TEST_EVENTS"; }

_test_apt() {
    local action='' arg package='' count=0 source
    for arg in "$@"; do
        case "$arg" in
            update|install) action="$arg" ;;
            linux-xanmod*) package="$arg" ;;
        esac
    done
    if [[ "$action" == update ]]; then
        [[ ! -f "$TEST_STATE/update-count" ]] || read -r count < "$TEST_STATE/update-count"
        count=$((count + 1))
        printf '%s\n' "$count" > "$TEST_STATE/update-count"
        printf 'update:%s\n' "$count" >> "$TEST_EVENTS"
        # A stale releases source must be removed before even the first update.
        for source in "$TEST_APT/sources.list" "$TEST_APT/sources.list.d/"*.list \
            "$TEST_APT/sources.list.d/"*.sources; do
            [[ -f "$source" ]] || continue
            if grep -q 'deb\.xanmod\.org' "$source" && grep -qw releases "$source"; then
                printf 'stale-source:%s\n' "$source" >> "$TEST_EVENTS"
                return 100
            fi
        done
        [[ "$FAIL_STEP" != "update-$count" ]] || return 100
    elif [[ "$action" == install && -n "$package" ]]; then
        printf 'kernel:%s\n' "$package" >> "$TEST_EVENTS"
        # Failure may follow partial package changes. Config rollback is not a
        # promise to undo dpkg or its package hooks.
        printf 'package-manager-was-called\n' > "$TEST_STATE/package-attempt"
        [[ "$FAIL_STEP" != kernel ]] || return 100
    elif [[ "$action" == install ]]; then
        printf 'dependencies\n' >> "$TEST_EVENTS"
        [[ "$FAIL_STEP" != dependencies ]] || return 100
    else
        printf 'unexpected-apt:%s\n' "$*" >> "$TEST_EVENTS"
        return 90
    fi
    return 0
}
apt-get() { _test_apt "$@"; }
apt() { _test_apt "$@"; }

wget() {
    local output='' url='' payload=''
    while (( $# )); do
        case "$1" in
            -O|-qO|--output-document) output="$2"; shift 2 ;;
            -O*|-qO*) output="${1#*O}"; shift ;;
            --output-document=*) output="${1#*=}"; shift ;;
            http://*|https://*) url="$1"; shift ;;
            *) shift ;;
        esac
    done
    case "$url" in
        https://dl.xanmod.org/archive.key)
            printf 'download:key\n' >> "$TEST_EVENTS"
            [[ "$FAIL_STEP" != key-download ]] || return 8
            payload='downloaded-archive-key'
            ;;
        https://dl.xanmod.org/check_x86-64_psabi.sh)
            printf 'download:cpu\n' >> "$TEST_EVENTS"
            # Despite its .sh extension, the upstream helper is an AWK program.
            # It reports its level on stdout and exits with level + 1 (v3 => 4).
            payload=$(printf '#!/usr/bin/awk -f\nBEGIN {\n    level = %s\n    print "cpu-helper:" level >> ENVIRON["TEST_EVENTS"]\n    print "CPU supports x86-64-v" level\n    exit level + 1\n}\n' \
                "$TEST_CPU_LEVEL")
            ;;
        *)
            printf 'unexpected-download:%s\n' "$url" >> "$TEST_EVENTS"
            return 91
            ;;
    esac
    if [[ "$output" == - ]]; then
        printf '%s\n' "$payload"
    elif [[ -n "$output" ]]; then
        printf '%s\n' "$payload" > "$output"
    else
        return 92
    fi
}

gpg() {
    local output=''
    printf 'import:key\n' >> "$TEST_EVENTS"
    while (( $# )); do
        case "$1" in
            -o|--output) output="$2"; shift 2 ;;
            --output=*) output="${1#*=}"; shift ;;
            *) shift ;;
        esac
    done
    [[ -n "$output" ]] || return 93
    if [[ "$FAIL_STEP" == key-import ]]; then
        printf 'partial-key\n' > "$output"
        return 2
    fi
    printf 'new-archive-key\n' > "$output"
}

BBR_grub() {
    printf 'grub\n' >> "$TEST_EVENTS"
    [[ "$FAIL_STEP" != grub ]]
}
"""


class XanmodInstallerTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="xanmod-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.apt = self.root / "etc/apt"
        self.source_parts = self.apt / "sources.list.d"
        self.keyrings = self.root / "usr/share/keyrings"
        self.state = self.root / "state"
        self.work = self.root / "work"
        self.tmp = self.root / "tmp"
        for directory in (self.source_parts, self.keyrings, self.state, self.work, self.tmp):
            directory.mkdir(parents=True)
        self.events_file = self.state / "events"
        self.key = self.keyrings / "xanmod-archive-keyring.gpg"
        self.canonical_source = self.source_parts / "xanmod-kernel.list"

    def seed_existing_configuration(self):
        self.canonical_source.write_text(
            "deb [arch=amd64 signed-by=/usr/share/keyrings/xanmod-archive-keyring.gpg] "
            "http://deb.xanmod.org releases main\n"
        )
        (self.source_parts / "xanmod-release.list").write_text(
            "deb http://deb.xanmod.org releases main\n"
        )
        for filename in ("xanmod-kernel.sources", "xanmod-release.sources"):
            (self.source_parts / filename).write_text(
                "Types: deb\nURIs: http://deb.xanmod.org\n"
                "Suites: releases\nComponents: main\n"
            )
        (self.apt / "sources.list").write_text(
            "# Distribution sources\n"
            "deb http://deb.debian.org/debian trixie main\n"
            "deb http://deb.xanmod.org releases main\n"
            "deb-src http://deb.debian.org/debian trixie main\n"
        )
        (self.source_parts / "debian.sources").write_text(
            "Types: deb\nURIs: http://deb.debian.org/debian\n"
            "Suites: trixie\nComponents: main\n"
        )
        self.key.write_bytes(b"original-archive-key\n")
        self.key.chmod(0o640)

    def snapshot_configuration(self):
        return {
            str(path.relative_to(self.root)): (path.read_bytes(), path.stat().st_mode & 0o777)
            for base in (self.apt, self.keyrings)
            for path in base.rglob("*")
            if path.is_file()
        }

    def run_installer(self, failure="", codename="trixie", ubuntu_codename="", cpu="3"):
        for filename in ("events", "update-count", "package-attempt"):
            (self.state / filename).unlink(missing_ok=True)
        script = (REPO_ROOT / "tcpx.sh").read_text()
        start = script.index("# 统一 Xanmod 安装引擎")
        end = script.index("\ncheck_sys_official_xanmod_main()", start)
        installer = script[start:end]
        replacements = {
            "/etc/apt": str(self.apt),
            "/usr/share/keyrings": str(self.keyrings),
            "/etc/os-release": str(self.root / "etc/os-release"),
            "/tmp": str(self.tmp),
        }
        # One substitution pass avoids rewriting /tmp inside our replacement
        # paths, whose TemporaryDirectory prefix may itself be under /tmp.
        pattern = "|".join(re.escape(path) for path in replacements)
        installer = re.sub(pattern, lambda match: replacements[match.group()], installer)
        (self.root / "etc/os-release").write_text(
            f"ID=debian\nVERSION_CODENAME={shlex.quote(codename)}\n"
            f"UBUNTU_CODENAME={shlex.quote(ubuntu_codename)}\n"
        )
        harness = self.root / "harness.sh"
        harness.write_text(
            COMMAND_STUBS
            + "\n"
            + installer
            + r'''
trap ':' RETURN
trap -p RETURN > "$TEST_STATE/trap-before"
install_xanmod_generic lts
result=$?
printf '%s\n' "$PWD" > "$TEST_STATE/cwd-after"
trap -p RETURN > "$TEST_STATE/trap-after"
exit "$result"
'''
        )
        environment = os.environ.copy()
        environment.update(
            OS_TYPE="Debian", OS_ID="debian", OS_ARCH="x86_64", OS_VERSION_ID="13",
            VERSION_CODENAME=codename, UBUNTU_CODENAME=ubuntu_codename,
            INFO="[信息]", ERROR="[错误]", TIP="[注意]",
            TEST_APT=str(self.apt), TEST_STATE=str(self.state),
            TEST_EVENTS=str(self.events_file), TEST_CPU_LEVEL=cpu, FAIL_STEP=failure,
        )
        result = subprocess.run(
            ["bash", str(harness)], cwd=self.work, env=environment,
            capture_output=True, text=True, timeout=15,
        )
        self.output = result.stdout + result.stderr
        self.events = self.events_file.read_text().splitlines() if self.events_file.exists() else []
        return result

    def assert_failed_without_grub(self, result):
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assertNotIn("grub", self.events, self.output)
        self.assertNotIn("内核安装完毕", self.output)

    def assert_new_repository(self, suite="trixie"):
        source = self.canonical_source.read_text()
        self.assertRegex(source, rf"https?://deb\.xanmod\.org/?\s+{suite}\s+main")
        self.assertNotIn("releases main", source)
        self.assertIn(f"signed-by={self.key}", source)
        self.assertEqual(self.key.read_bytes(), b"new-archive-key\n")

    def test_success_repairs_old_and_duplicate_sources(self):
        self.seed_existing_configuration()
        unrelated = (self.source_parts / "debian.sources").read_bytes()
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, self.output)
        self.assert_new_repository()
        self.assertEqual((self.source_parts / "debian.sources").read_bytes(), unrelated)
        self.assertEqual(
            (self.apt / "sources.list").read_text(),
            "# Distribution sources\n"
            "deb http://deb.debian.org/debian trixie main\n"
            "deb-src http://deb.debian.org/debian trixie main\n",
        )
        for filename in ("xanmod-release.list", "xanmod-kernel.sources", "xanmod-release.sources"):
            self.assertFalse((self.source_parts / filename).exists(), filename)
        self.assertFalse(any(event.startswith("stale-source:") for event in self.events))
        expected = ["update:1", "dependencies", "update:2", "kernel:linux-xanmod-lts-x64v3", "grub"]
        self.assertEqual([event for event in self.events if event in expected], expected)
        self.assertEqual(self.events.count("grub"), 1)
        self.assertIn("内核安装完毕", self.output)
        # The upstream AWK helper exits with level + 1, which is 4 for v3.
        self.assertIn("cpu-helper:3", self.events)
        self.assertIn("kernel:linux-xanmod-lts-x64v3", self.events)
        self.assertEqual((self.state / "cwd-after").read_text().strip(), str(self.work))
        self.assertEqual((self.state / "trap-before").read_text(), (self.state / "trap-after").read_text())
        self.assertEqual(list(self.tmp.iterdir()), [])

    def check_configuration_rollback(self, failure):
        self.seed_existing_configuration()
        before = self.snapshot_configuration()
        result = self.run_installer(failure=failure)
        self.assert_failed_without_grub(result)
        self.assertEqual(self.snapshot_configuration(), before, self.output)
        if failure != "kernel":
            self.assertFalse(any(event.startswith("kernel:") for event in self.events), self.events)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_key_download_failure_restores_configuration(self):
        self.check_configuration_rollback("key-download")

    def test_key_import_failure_restores_configuration(self):
        self.check_configuration_rollback("key-import")

    def test_initial_update_failure_restores_configuration(self):
        self.check_configuration_rollback("update-1")

    def test_dependency_install_failure_restores_configuration(self):
        self.check_configuration_rollback("dependencies")

    def test_repository_update_failure_restores_configuration(self):
        self.check_configuration_rollback("update-2")

    def test_kernel_install_failure_restores_configuration(self):
        self.check_configuration_rollback("kernel")
        self.assertTrue((self.state / "package-attempt").exists())

    def test_grub_failure_reports_failure_but_keeps_valid_repository(self):
        self.seed_existing_configuration()
        result = self.run_installer(failure="grub")
        self.assertNotEqual(result.returncode, 0, self.output)
        self.assert_new_repository()
        self.assertIn("kernel:linux-xanmod-lts-x64v3", self.events)
        self.assertEqual(self.events.count("grub"), 1)
        self.assertNotIn("内核安装完毕", self.output)

    def test_fresh_install_failure_removes_new_configuration(self):
        before = self.snapshot_configuration()
        result = self.run_installer(failure="update-2")
        self.assert_failed_without_grub(result)
        self.assertEqual(self.snapshot_configuration(), before, self.output)

    def test_supported_mint_codename_takes_precedence(self):
        result = self.run_installer(codename="zena", ubuntu_codename="noble")
        self.assertEqual(result.returncode, 0, self.output)
        self.assert_new_repository("zena")

    def test_ubuntu_derivative_uses_supported_base_codename(self):
        result = self.run_installer(codename="unsupported-derivative", ubuntu_codename="noble")
        self.assertEqual(result.returncode, 0, self.output)
        self.assert_new_repository("noble")

    def test_unknown_codename_is_rejected_before_changes(self):
        self.seed_existing_configuration()
        before = self.snapshot_configuration()
        result = self.run_installer(codename="unsupported")
        self.assert_failed_without_grub(result)
        self.assertEqual(self.snapshot_configuration(), before)
        self.assertEqual(self.events, ["preflight"])

    def test_mixed_repository_files_are_not_deleted(self):
        mixed_files = [
            ("mixed-list", "xanmod-kernel.list",
                "deb http://deb.xanmod.org releases main\n"
                "deb http://deb.debian.org/debian trixie main\n",
            ),
            ("misleading-comment", "xanmod-kernel.list",
                "deb http://deb.debian.org/debian trixie main # https://deb.xanmod.org \n",
            ),
            ("mixed-sources", "xanmod-release.sources",
                "Types: deb\nURIs: http://deb.xanmod.org\nSuites: releases\nComponents: main\n\n"
                "Types: deb\nURIs: http://deb.debian.org/debian\nSuites: trixie\nComponents: main\n",
            ),
            ("no-space-uris", "xanmod-release.sources",
                "Types: deb\nURIs: http://deb.xanmod.org\nSuites: releases\nComponents: main\n\n"
                "Types: deb\nURIs:http://deb.debian.org/debian\nSuites: trixie\nComponents: main\n",
            ),
            ("lowercase-uris", "xanmod-release.sources",
                "Types: deb\nURIs: http://deb.xanmod.org\nSuites: releases\nComponents: main\n\n"
                "Types: deb\nuris: http://deb.debian.org/debian\nSuites: trixie\nComponents: main\n",
            ),
        ]
        for label, filename, content in mixed_files:
            with self.subTest(case=label):
                self.seed_existing_configuration()
                (self.source_parts / filename).write_text(content)
                before = self.snapshot_configuration()
                result = self.run_installer()
                self.assert_failed_without_grub(result)
                self.assertEqual(self.snapshot_configuration(), before)
                self.assertFalse(any(event.startswith("update:") for event in self.events))

    def test_repository_name_in_comment_does_not_remove_unrelated_source(self):
        self.seed_existing_configuration()
        comment_line = "deb http://deb.debian.org/debian trixie main # https://deb.xanmod.org \n"
        original = (self.apt / "sources.list").read_text() + comment_line
        (self.apt / "sources.list").write_text(original)
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, self.output)
        self.assertEqual(
            (self.apt / "sources.list").read_text(),
            original.replace("deb http://deb.xanmod.org releases main\n", ""),
        )
        self.assert_new_repository()

    def test_deb822_uri_field_variants_are_supported(self):
        variants = {
            "lowercase": "types: deb\nuris: https://deb.xanmod.org\nsuites: releases\ncomponents: main\n",
            "no-space": "Types: deb\nURIs:https://deb.xanmod.org\nSuites: releases\nComponents: main\n",
            "continuation": (
                "Types: deb\nURIs:\n https://deb.xanmod.org\n http://deb.xanmod.org/\n"
                "Suites: releases\nComponents: main\n"
            ),
        }
        for label, content in variants.items():
            with self.subTest(case=label):
                self.seed_existing_configuration()
                (self.source_parts / "xanmod-release.sources").write_text(content)
                result = self.run_installer()
                self.assertEqual(result.returncode, 0, self.output)
                self.assert_new_repository()
                self.assertFalse((self.source_parts / "xanmod-release.sources").exists())

    def check_awk_cpu_package(self, cpu_level, package_level):
        result = self.run_installer(cpu=cpu_level)
        self.assertEqual(result.returncode, 0, self.output)
        self.assertIn(f"cpu-helper:{cpu_level}", self.events, self.output)
        packages = [event for event in self.events if event.startswith("kernel:")]
        self.assertEqual(packages, [f"kernel:linux-xanmod-lts-x64v{package_level}"])
        self.assertEqual(self.events.count("grub"), 1)
        self.assertIn("内核安装完毕", self.output)

    def test_awk_v1_cpu_with_exit_2_selects_v1_package(self):
        self.check_awk_cpu_package("1", "1")

    def test_awk_v2_cpu_with_exit_3_selects_v2_package(self):
        self.check_awk_cpu_package("2", "2")

    def test_awk_v3_cpu_with_exit_4_selects_v3_package(self):
        self.check_awk_cpu_package("3", "3")

    def test_awk_v4_cpu_with_exit_5_selects_available_v3_package(self):
        self.check_awk_cpu_package("4", "3")
        self.assertFalse(any("x64v4" in event for event in self.events))


if __name__ == "__main__":
    unittest.main(verbosity=2)
