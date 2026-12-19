"""The places that name the Python floor and the dependencies must agree."""

import re
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())


def package_name(requirement):
    return re.split(r"[\s<>=!~\[;]", requirement.strip(), maxsplit=1)[0].lower().replace("_", "-")


class ConsistencyTests(unittest.TestCase):
    def test_requirements_txt_matches_pyproject_dependencies(self):
        lines = (ROOT / "requirements.txt").read_text().splitlines()
        requirements = {package_name(line) for line in lines if line.strip() and not line.startswith("#")}
        declared = {package_name(dep) for dep in PYPROJECT["project"]["dependencies"]}
        self.assertEqual(requirements, declared)

    def test_python_floor_is_the_same_everywhere(self):
        floor = tuple(int(n) for n in re.fullmatch(r">=(\d+)\.(\d+)", PYPROJECT["project"]["requires-python"]).groups())
        pinned = tuple(int(n) for n in (ROOT / ".python-version").read_text().strip().split(".")[:2])
        self.assertGreaterEqual(pinned, floor)
        installer = (ROOT / "install.sh").read_text()
        message = re.search(r"Python (\d+)\.(\d+)\+ is required", installer)
        minor_check = re.search(r'"\$minor" -ge (\d+)', installer)
        self.assertEqual((int(message[1]), int(message[2])), floor)
        self.assertEqual((3, int(minor_check[1])), floor)


if __name__ == "__main__":
    unittest.main()
