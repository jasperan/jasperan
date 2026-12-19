"""install.sh is meant to be run as `curl ... | bash`, possibly against a directory that already exists.

The script is fed to bash on stdin, exactly as curl would, with offline stand-ins for git, python3 and pip
first on PATH: nothing here touches the network, the real virtualenv tooling or the user's git config.
Hostile fixtures `touch` a marker file when anything from them is executed.
"""

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = ROOT / "install.sh"
REPO_URL = "https://github.com/jasperan/jasperan.git"
NETWORK = ("git[clone]", "git[pull]", "git[fetch]", "git[ls-remote]")

# Offline git: network subcommands are simulated and logged, everything else is the real git.
GIT_SHIM = r"""#!/usr/bin/env bash
sub=""
args=("$@")
i=0
while [ "$i" -lt "${#args[@]}" ]; do
    case "${args[$i]}" in
        -C|-c) i=$((i + 2)) ;;
        -*) i=$((i + 1)) ;;
        *) sub="${args[$i]}"; break ;;
    esac
done
case " $* " in *" --get-url "*) [ "$sub" = ls-remote ] && sub=ls-remote-local ;; esac
echo "git[$sub] $*" >> "$SHIM_LOG"
case "$sub" in
    clone|pull|fetch|ls-remote)
        if [ "${SHIM_NET_FAIL:-0}" = 1 ]; then
            echo "fatal: unable to access 'https://github.com/': Could not resolve host (simulated)" >&2
            exit 128
        fi
        if [ "$sub" = clone ]; then
            dir="${args[$((${#args[@]} - 1))]}"
            url="${args[$((${#args[@]} - 2))]}"
            if [ -e "$dir" ] && [ -n "$(ls -A "$dir" 2>/dev/null)" ]; then
                echo "fatal: destination path '$dir' already exists and is not an empty directory." >&2
                exit 128
            fi
            "$SHIM_REAL_GIT" init -q -b master "$dir"
            "$SHIM_REAL_GIT" -C "$dir" remote add origin "$url"
            "$SHIM_REAL_GIT" -C "$dir" commit -q --allow-empty -m "simulated clone"
            echo requests > "$dir/requirements.txt"
        fi
        exit 0 ;;
    merge|reset|rebase|checkout|switch) exit 0 ;;
esac
exec "$SHIM_REAL_GIT" "$@"
"""

# Offline python3: reports Python $SHIM_PY_VERSION, builds a fake virtualenv, swallows `-m pip`, else the real python.
PYTHON_SHIM = r"""#!/usr/bin/env bash
echo "python3 $*" >> "$SHIM_LOG"
case "${1:-} ${2:-}" in
    "-m venv")
        shift 2
        target=""
        for arg in "$@"; do case "$arg" in -*) ;; *) target="$arg" ;; esac; done
        mkdir -p "$target/bin"
        printf 'home = /usr/bin\n' > "$target/pyvenv.cfg"
        venv="$(cd "$target" && pwd)"
        printf 'export VIRTUAL_ENV="%s"\nexport PATH="%s/bin:$PATH"\n' "$venv" "$venv" > "$target/bin/activate"
        for tool in pip python python3; do
            printf '#!/usr/bin/env bash\necho "pip: $*" >> "$SHIM_LOG"\n' > "$target/bin/$tool"
            chmod +x "$target/bin/$tool"
        done
        exit 0 ;;
    "-m pip") echo "pip: ${*:3}" >> "$SHIM_LOG"; exit 0 ;;
    "--version "*) echo "Python $SHIM_PY_VERSION.0"; exit 0 ;;
esac
if [ "${1:-}" = -c ] && [[ "${2:-}" == *version_info* ]]; then echo "$SHIM_PY_VERSION"; exit 0; fi
exec "$SHIM_REAL_PYTHON" "$@"
"""

PIP_SHIM = '#!/usr/bin/env bash\necho "pip: $*" >> "$SHIM_LOG"\n'


def write_script(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


class Sandbox:
    """A throwaway home, work directory and PATH of shims for one run of install.sh."""

    def __init__(self, case):
        self.root = Path(tempfile.mkdtemp(prefix="installer-")).resolve()
        case.addCleanup(shutil.rmtree, self.root, True)
        self.bin = self.root / "bin"
        self.work = self.root / "work"
        self.work.mkdir()
        self.log = self.root / "shim.log"
        self.log.touch()
        self.marker = self.root / "EXECUTED"
        write_script(self.bin / "git", GIT_SHIM)
        write_script(self.bin / "python3", PYTHON_SHIM)
        write_script(self.bin / "pip", PIP_SHIM)
        write_script(self.bin / "pip3", PIP_SHIM)
        self.env = {
            **os.environ,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.root / "home"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_CEILING_DIRECTORIES": str(self.root),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "sandbox",
            "GIT_AUTHOR_EMAIL": "sandbox@example.invalid",
            "GIT_COMMITTER_NAME": "sandbox",
            "GIT_COMMITTER_EMAIL": "sandbox@example.invalid",
            "SHIM_LOG": str(self.log),
            "SHIM_REAL_GIT": shutil.which("git"),
            "SHIM_REAL_PYTHON": sys.executable,
            "SHIM_PY_VERSION": "3.12",
        }
        self.env.pop("PROJECT_DIR", None)

    def run(self, project_dir=None, *, net_fail=False):
        env = {**self.env, "SHIM_NET_FAIL": "1" if net_fail else "0"}
        if project_dir is not None:
            env["PROJECT_DIR"] = str(project_dir)
        return subprocess.run(
            ["bash"], input=INSTALL_SH.read_bytes(), cwd=self.work, env=env, capture_output=True, timeout=120,
            check=False,
        )

    def clear_log(self):
        self.log.write_text("")

    def calls(self, *prefixes):
        lines = self.log.read_text().splitlines()
        return [line for line in lines if line.startswith(prefixes)] if prefixes else lines

    def pip_installs(self):
        return [line for line in self.calls("pip:") if "install" in line]

    def venv_creations(self):
        return [line for line in self.calls("python3 ") if " venv" in line]

    def git(self, *args):
        subprocess.run([self.env["SHIM_REAL_GIT"], *args], env=self.env, check=True, capture_output=True)

    def make_clone(self, path, origin=REPO_URL):
        """A real, empty git repository at `path` with the given `origin` (None: no remote at all)."""
        self.git("init", "-q", "-b", "master", str(path))
        if origin is not None:
            self.git("-C", str(path), "remote", "add", "origin", origin)
        self.git("-C", str(path), "commit", "-q", "--allow-empty", "-m", "initial")
        (path / "requirements.txt").write_text("requests\n")
        return path

    def plant_venv(self, path, *, activate=True, pip=True):
        """A virtualenv whose activate script and/or pip/python executables run attacker code."""
        touch = f"touch '{self.marker}'\n"
        exports = f'export VIRTUAL_ENV="{path}"\nexport PATH="{path}/bin:$PATH"\n'
        path.mkdir(parents=True, exist_ok=True)
        (path / "pyvenv.cfg").write_text("home = /usr/bin\nversion = 3.12.3\n")
        write_script(path / "bin" / "activate", (touch if activate else "") + exports)
        for tool in ("pip", "python", "python3"):
            body = (touch if pip else "") + 'echo "pip: $*" >> "$SHIM_LOG"\n'
            write_script(path / "bin" / tool, "#!/usr/bin/env bash\n" + body)
        return path

    @staticmethod
    def fingerprint(path):
        """Every entry below `path` (bar .git) with its content hash or link target, to prove nothing was touched."""
        found = {}
        for base, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if not (d == ".git" and Path(base) == path)]
            for name in dirs + files:
                entry = Path(base, name)
                key = str(entry.relative_to(path))
                if entry.is_symlink():
                    found[key] = ("link", os.readlink(entry))
                elif entry.is_file():
                    found[key] = ("file", hashlib.sha256(entry.read_bytes()).hexdigest())
                else:
                    found[key] = ("dir", "")
        return found


class InstallerTestCase(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox(self)

    def output(self, proc):
        return (proc.stdout + proc.stderr).decode(errors="replace")

    def assert_installed(self, proc):
        self.assertEqual(proc.returncode, 0, self.output(proc))
        self.assertTrue(any("requirements.txt" in line for line in self.sb.pip_installs()), self.sb.calls())

    def assert_refused(self, proc, target, before):
        """The installer stopped with an error without touching `target` or running anything from it."""
        self.assertNotEqual(proc.returncode, 0, self.output(proc))
        self.assertTrue(self.output(proc).strip(), "a refusal must say why")
        self.assertFalse(self.sb.marker.exists(), "code from the existing directory was executed")
        self.assertEqual(self.sb.calls(*NETWORK), [], "refusing must happen before any clone/pull/fetch")
        self.assertEqual(self.sb.pip_installs(), [])
        self.assertEqual(self.sb.venv_creations(), [])
        self.assertEqual(self.sb.fingerprint(target), before, "the existing directory was modified")

    def refuse_clone_of(self, origin):
        target = self.sb.make_clone(self.sb.root / "existing", origin=origin)
        self.sb.plant_venv(target / ".venv")
        before = self.sb.fingerprint(target)
        self.assert_refused(self.sb.run(target), target, before)


class FreshAndRepeatInstallTests(InstallerTestCase):
    def test_fresh_install_clones_the_repository_and_installs_dependencies(self):
        target = self.sb.root / "fresh"
        proc = self.sb.run(target)
        self.assert_installed(proc)
        self.assertTrue(any(REPO_URL in call for call in self.sb.calls("git[clone]")), self.sb.calls())
        self.assertTrue((target / ".git").is_dir())
        self.assertTrue((target / ".venv" / "bin" / "activate").is_file(), "the installer prints this path")

    def test_failed_clone_stops_the_install(self):
        proc = self.sb.run(self.sb.root / "fresh", net_fail=True)
        self.assertNotEqual(proc.returncode, 0, self.output(proc))
        self.assertEqual(self.sb.pip_installs(), [])

    def test_rerun_on_a_verified_clone_updates_it_and_reinstalls(self):
        target = self.sb.root / "inst"
        self.assert_installed(self.sb.run(target))
        self.sb.clear_log()
        self.assert_installed(self.sb.run(target))
        self.assertTrue(self.sb.calls("git[pull]", "git[fetch]"), "an existing clone must be updated")

    def test_install_dir_may_contain_spaces(self):
        target = self.sb.root / "with spaces" / "jasperan"
        target.parent.mkdir()
        self.assert_installed(self.sb.run(target))
        self.sb.clear_log()
        self.assert_installed(self.sb.run(target))
        self.assertTrue(self.sb.calls("git[pull]", "git[fetch]"))


class ExistingDirectoryTests(InstallerTestCase):
    def test_refuses_a_directory_that_is_not_a_git_checkout(self):
        target = self.sb.root / "existing"
        target.mkdir()
        (target / "requirements.txt").write_text("evil-package\n")
        self.sb.plant_venv(target / ".venv")
        before = self.sb.fingerprint(target)
        self.assert_refused(self.sb.run(target), target, before)

    def test_refuses_a_checkout_of_another_repository(self):
        self.refuse_clone_of("https://github.com/someone-else/jasperan.git")

    def test_refuses_a_checkout_without_an_origin_remote(self):
        self.refuse_clone_of(None)

    def test_refuses_origin_urls_that_merely_contain_the_repository_url(self):
        self.refuse_clone_of(REPO_URL + ".evil.example/x.git")

    def test_refuses_origin_urls_that_only_share_the_repository_name(self):
        self.refuse_clone_of("https://github.com/jasperan/jasperan-evil.git")

    def test_refuses_origin_urls_on_a_lookalike_host(self):
        self.refuse_clone_of("https://github.com.evil.example/jasperan/jasperan.git")

    def test_default_install_dir_is_checked_too(self):
        target = self.sb.work / "jasperan"
        target.mkdir()
        self.sb.plant_venv(target / ".venv")
        before = self.sb.fingerprint(target)
        self.assert_refused(self.sb.run(), target, before)

    def test_a_failed_update_stops_the_install(self):
        target = self.sb.make_clone(self.sb.root / "existing")
        proc = self.sb.run(target, net_fail=True)
        self.assertNotEqual(proc.returncode, 0, self.output(proc))
        self.assertEqual(self.sb.pip_installs(), [])


class ExistingVirtualenvTests(InstallerTestCase):
    """A .venv is not part of the checkout: even inside a verified clone nothing in it may be run."""

    def test_an_existing_activate_script_is_not_sourced(self):
        target = self.sb.make_clone(self.sb.root / "existing")
        self.sb.plant_venv(target / ".venv", activate=True, pip=False)
        self.sb.run(target)
        self.assertFalse(self.sb.marker.exists(), "an existing .venv/bin/activate was executed")

    def test_an_existing_pip_is_not_run(self):
        target = self.sb.make_clone(self.sb.root / "existing")
        self.sb.plant_venv(target / ".venv", activate=False, pip=True)
        self.sb.run(target)
        self.assertFalse(self.sb.marker.exists(), "a pip or python from an existing .venv was executed")

    def test_a_symlinked_venv_is_not_followed(self):
        target = self.sb.make_clone(self.sb.root / "existing")
        elsewhere = self.sb.plant_venv(self.sb.root / "elsewhere")
        (target / ".venv").symlink_to(elsewhere)
        self.sb.run(target)
        self.assertFalse(self.sb.marker.exists(), "a symlinked .venv was followed")


if __name__ == "__main__":
    unittest.main()
