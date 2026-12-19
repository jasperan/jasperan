"""generate_images: template rendering, committed outputs and settings handling (fully offline)."""

import ast
import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import generate_images
from github_stats import Stats

ROOT = Path(__file__).resolve().parent.parent
TOKEN = re.compile(r"\{\{ (\w+) \}\}")


@contextlib.contextmanager
def scratch_cwd(*, templates=True, config=None):
    """generate_images reads templates/ and writes generated/ relative to the CWD: never run it in the repo."""
    old = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        if templates:
            shutil.copytree(ROOT / "templates", Path(tmp) / "templates")
        if config is not None:
            Path(tmp, "config.yaml").write_text(config)
        os.chdir(tmp)
        try:
            yield Path(tmp)
        finally:
            os.chdir(old)


def make_stats(*, name="Ada Lovelace", languages=None):
    """A real Stats with every cached value pre-filled, so no property reaches for the network."""
    s = Stats("octocat", "token", None)
    s._name = name
    s._stargazers = 1234
    s._forks = 56
    s._total_contributions = 7890
    s._lines_changed = (6000, 4000)
    s._views = 42
    s._repos = {"octocat/a", "octocat/b", "octocat/c"}
    s._languages = languages or {
        "Python": {"size": 700, "occurrences": 2, "color": "#3572A5", "prop": 70.0},
        "C++": {"size": 300, "occurrences": 1, "color": None, "prop": 30.0},
    }
    return s


def render(name="Ada Lovelace", languages=None):
    async def both():
        s = make_stats(name=name, languages=languages)
        await asyncio.gather(generate_images.generate_languages(s), generate_images.generate_overview(s))

    with scratch_cwd() as tmp:
        asyncio.run(both())
        return (
            (tmp / "generated" / "overview.svg").read_text(),
            (tmp / "generated" / "languages.svg").read_text(),
        )


def replaced_tokens(function):
    """The {{ tokens }} a generator function substitutes, read from its `output.replace("{{ x }}", ...)` calls."""
    tree = ast.parse((ROOT / "generate_images.py").read_text())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == function)
    found = set()
    for call in ast.walk(fn):
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "replace"
            and call.args
            and isinstance(call.args[0], ast.Constant)
            and isinstance(call.args[0].value, str)
        ):
            match = TOKEN.fullmatch(call.args[0].value)
            if match:
                found.add(match[1])
    return found


class TemplateTests(unittest.TestCase):
    def test_every_template_token_is_substituted_and_nothing_else(self):
        for function, template in (("generate_overview", "overview"), ("generate_languages", "languages")):
            tokens = set(TOKEN.findall((ROOT / "templates" / f"{template}.svg").read_text()))
            self.assertTrue(tokens, template)
            self.assertEqual(replaced_tokens(function), tokens, template)

    def test_overview_renders_every_statistic(self):
        overview, _ = render()
        self.assertNotIn("{{", overview)
        self.assertIn("Ada Lovelace's GitHub Statistics", overview)
        row = r"<tr[^>]*><td>(?:<svg.*?</svg>)?([^<]*)</td><td>([^<]*)</td></tr>"
        rows = dict(re.findall(row, overview, re.DOTALL))
        self.assertEqual(
            rows,
            {
                "Stars": "1,234",
                "Forks": "56",
                "All-time contributions": "7,890",
                "Lines of code changed": "10,000",
                "Repository views (past two weeks)": "42",
                "Repositories with contributions": "3",
            },
        )

    def test_languages_render_largest_first_with_a_fallback_colour(self):
        _, languages = render()
        self.assertNotIn("{{", languages)
        self.assertLess(languages.index("Python"), languages.index("C++"))
        self.assertIn("background-color: #3572A5;width: 70.000%;", languages)
        self.assertIn("background-color: #000000;width: 30.000%;", languages)
        self.assertIn("70.00%", languages)

    def test_names_with_regex_replacement_syntax_are_rendered_literally(self):
        name = r"Eve \g<0> \1 \\ \n \d $1"
        overview, _ = render(name=name)
        self.assertIn(f"{name}'s GitHub Statistics", overview)
        language = r"Weird\1\g<0>Lang"
        _, languages = render(
            languages={language: {"size": 1, "occurrences": 1, "color": "#123456", "prop": 100.0}}
        )
        self.assertIn(f'<span class="lang">{language}</span>', languages)


class CommittedOutputTests(unittest.TestCase):
    def test_templates_and_committed_outputs_are_well_formed_svg(self):
        for folder in ("templates", "generated"):
            for name in ("overview", "languages"):
                path = ROOT / folder / f"{name}.svg"
                with self.subTest(path=str(path.relative_to(ROOT))):
                    ET.parse(path)
                    if folder == "generated":
                        self.assertNotIn("{{", path.read_text())

    def test_readme_embeds_the_committed_outputs(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in ("overview", "languages"):
            self.assertIn(f"](./generated/{name}.svg)", readme)
            self.assertTrue((ROOT / "generated" / f"{name}.svg").is_file(), name)

    def test_outputs_the_readme_embeds_are_tracked_and_not_gitignored(self):
        if not (ROOT / ".git").exists():
            self.skipTest("not a git checkout")
        paths = ["generated/overview.svg", "generated/languages.svg"]
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", *paths], cwd=ROOT, capture_output=True, check=False
        )
        self.assertEqual(tracked.returncode, 0, tracked.stderr.decode())
        for path in paths:
            ignored = subprocess.run(["git", "check-ignore", "--no-index", "-q", path], cwd=ROOT, check=False)
            self.assertEqual(ignored.returncode, 1, f"{path} is gitignored but the profile README renders it")


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class MainSettingsTests(unittest.TestCase):
    def run_main(self, env, config=None):
        """Run main() with a recording Stats; returns the (args, kwargs) it was built with."""
        built = []
        with (
            scratch_cwd(templates=False, config=config),
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(generate_images, "Stats", lambda *a, **k: built.append((a, k))),
            mock.patch.object(generate_images, "generate_overview", mock.AsyncMock()),
            mock.patch.object(generate_images, "generate_languages", mock.AsyncMock()),
            mock.patch.object(generate_images.aiohttp, "ClientSession", FakeSession),
        ):
            asyncio.run(generate_images.main())
        self.assertEqual(len(built), 1)
        return built[0]

    def test_environment_wins_over_config_yaml(self):
        config = "ACCESS_TOKEN: cfg-token\nGITHUB_ACTOR: cfg-user\n"
        args, _ = self.run_main({"ACCESS_TOKEN": "env-token", "GITHUB_ACTOR": "env-user"}, config)
        self.assertEqual(args[:2], ("env-user", "env-token"))

    def test_config_yaml_fills_what_the_environment_lacks(self):
        config = "GITHUB_ACTOR: cfg-user\nEXCLUDED: 'a/b, c/d'\nEXCLUDED_LANGS: 'HTML, CSS'\n"
        args, kwargs = self.run_main({"ACCESS_TOKEN": "env-token"}, config)
        self.assertEqual(args[:2], ("cfg-user", "env-token"))
        self.assertEqual(kwargs, {"exclude_repos": {"a/b", "c/d"}, "exclude_langs": {"HTML", "CSS"}})

    def test_no_exclusions_means_none(self):
        _, kwargs = self.run_main({"ACCESS_TOKEN": "t", "GITHUB_ACTOR": "u"}, config="")
        self.assertEqual(kwargs, {"exclude_repos": None, "exclude_langs": None})

    def test_missing_token_exits_with_an_actionable_message(self):
        with self.assertRaises(SystemExit) as raised:
            self.run_main({"GITHUB_ACTOR": "u"}, config="EXCLUDED: x\n")
        message = str(raised.exception.code)
        self.assertIn("ACCESS_TOKEN", message)
        self.assertIn("config.yaml", message)

    def test_config_yaml_holding_the_token_is_gitignored(self):
        ignored = (ROOT / ".gitignore").read_text().split()
        self.assertIn("config.yaml", ignored)


if __name__ == "__main__":
    unittest.main()
