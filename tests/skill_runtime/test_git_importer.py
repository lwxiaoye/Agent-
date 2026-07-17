import io
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from skill_runtime.importer import PackageImportError, SkillPackageImporter


COMMIT = "a" * 40


def valid_manifest():
    return {
        "skill_id": "search",
        "name": "Search",
        "version": "1.0.0",
        "developer": "Example",
        "license": "MIT",
        "short_description": "Search approved documentation",
        "detailed_description": "Searches only approved documentation sources.",
        "when_to_use": ["The user asks a documented question"],
        "when_not_to_use": ["The request needs private account data"],
        "examples": ["Find the current return policy"],
        "negative_examples": ["Reset my private password"],
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        "output_schema": {"type": "object", "additionalProperties": False},
        "entrypoint": "search:run",
        "permissions": ["network:none", "filesystem:temp"],
        "resource_limits": {},
    }


class FakeGitProcess:
    def __init__(self, args, kwargs, state):
        self.args = args
        self.kwargs = kwargs
        self.returncode = 0
        self._state = state
        output = self._perform()
        self.stdout = io.BytesIO(output)
        self.stderr = io.BytesIO(b"")

    def _perform(self):
        args = self.args
        if "init" in args:
            repository = Path(args[-1])
            repository.mkdir(parents=True, exist_ok=True)
            (repository / ".git").mkdir()
            (repository / ".git" / "config").write_text(
                f"clone-metadata-{self._state['generation']}", encoding="utf-8"
            )
        elif "checkout" in args:
            repository = Path(args[args.index("-C") + 1])
            (repository / "SKILL.md").write_text(
                "# Search\n\nUse approved sources.\n", encoding="utf-8"
            )
            (repository / "manifest.json").write_text(
                json.dumps(valid_manifest(), indent=self._state["generation"] % 4 + 1),
                encoding="utf-8",
            )
            (repository / "search.py").write_text(
                "def run(arguments):\n    return {'answer': 'ok'}\n",
                encoding="utf-8",
            )
            (repository / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
            (repository / ".gitattributes").write_text(
                "*.bin filter=lfs\n", encoding="utf-8"
            )
            (repository / ".gitmodules").write_text(
                "[submodule 'ignored-metadata']\n", encoding="utf-8"
            )
        elif "rev-parse" in args:
            return (self._state.get("head", COMMIT) + "\n").encode()
        elif "ls-files" in args:
            return self._state.get(
                "index",
                b"100644 1111111111111111111111111111111111111111 0\tSKILL.md\0",
            )
        return b""

    def wait(self, timeout=None):
        self._state.setdefault("timeouts", []).append(timeout)
        if self._state.get("timeout"):
            raise subprocess.TimeoutExpired(self.args, timeout)
        return self.returncode

    def kill(self):
        self._state["killed"] = True
        self._state["timeout"] = False


@pytest.fixture
def fake_git(monkeypatch):
    calls = []
    state = {"generation": 0}

    def create_process(args, **kwargs):
        state["generation"] += 1
        calls.append((args, kwargs))
        return FakeGitProcess(args, kwargs, state)

    monkeypatch.setattr(subprocess, "Popen", create_process)
    return calls, state


@pytest.mark.parametrize(
    ("url", "commit"),
    [
        ("ssh://example.com/repo.git", COMMIT),
        ("git://example.com/repo.git", COMMIT),
        ("file:///tmp/repo", COMMIT),
        ("http://example.com/repo.git", COMMIT),
        ("https://user:secret@example.com/repo.git", COMMIT),
        ("https://example.com/repo.git#main", COMMIT),
        ("https://example.com/repo.git?token=secret", COMMIT),
        ("https://localhost/repo.git", COMMIT),
        ("https://127.0.0.1/repo.git", COMMIT),
        ("https://10.0.0.8/repo.git", COMMIT),
        ("https://example.com/repo.git", "main"),
        ("https://example.com/repo.git", "A" * 40),
        ("https://example.com/repo.git", "a" * 39),
    ],
)
def test_git_import_requires_safe_https_url_and_exact_lowercase_commit(
    tmp_path, url, commit
):
    importer = SkillPackageImporter(tmp_path / "packages")

    with pytest.raises(PackageImportError) as failure:
        importer.import_git(url, commit)

    message = str(failure.value)
    assert "secret" not in message
    assert str(tmp_path) not in message


def test_git_uses_hardened_argument_arrays_and_minimal_environment(tmp_path, fake_git):
    calls, state = fake_git
    importer = SkillPackageImporter(tmp_path / "packages")

    imported = importer.import_git("https://example.com/repo.git", COMMIT)

    assert imported.manifest.skill_id == "search"
    assert state["timeouts"] and set(state["timeouts"]) == {60}
    assert all(isinstance(args, list) for args, _ in calls)
    assert all(kwargs["shell"] is False for _, kwargs in calls)
    assert all(kwargs["stdin"] is subprocess.DEVNULL for _, kwargs in calls)
    for _args, kwargs in calls:
        environment = kwargs["env"]
        assert environment["GIT_TERMINAL_PROMPT"] == "0"
        assert environment["GCM_INTERACTIVE"] == "Never"
        assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
        assert "GITHUB_TOKEN" not in environment
        assert "HOME" in environment
    flattened = [part for args, _ in calls for part in args]
    assert "credential.helper=" in flattened
    assert "http.followRedirects=false" in flattened
    assert "protocol.file.allow=never" in flattened
    assert "--no-tags" in flattened
    assert "--depth=1" in flattened
    assert COMMIT in flattened
    assert not imported.package_dir.joinpath(".git").exists()
    assert not imported.package_dir.joinpath(".gitignore").exists()
    assert not imported.package_dir.joinpath(".gitattributes").exists()
    assert not imported.package_dir.joinpath(".gitmodules").exists()


def test_git_digest_is_independent_of_clone_and_vcs_metadata(tmp_path, fake_git):
    importer = SkillPackageImporter(tmp_path / "packages")

    first = importer.import_git("https://example.com/repo.git", COMMIT)
    second = importer.import_git("https://example.com/repo.git", COMMIT)

    assert first == second
    assert first.package_dir.name == first.package_digest
    assert not list((tmp_path / "packages").glob(".git-import-*"))


def test_git_rejects_head_mismatch_and_cleans_partial_checkout(tmp_path, fake_git):
    _calls, state = fake_git
    state["head"] = "b" * 40
    package_root = tmp_path / "packages"

    with pytest.raises(PackageImportError, match="pinned commit"):
        SkillPackageImporter(package_root).import_git(
            "https://example.com/repo.git", COMMIT
        )

    assert not list(package_root.iterdir())


def test_git_rejects_submodule_entries_without_initializing_them(tmp_path, fake_git):
    calls, state = fake_git
    state["index"] = (
        b"160000 1111111111111111111111111111111111111111 0\tvendor/unsafe\0"
    )

    with pytest.raises(PackageImportError, match="submodules"):
        SkillPackageImporter(tmp_path / "packages").import_git(
            "https://example.com/repo.git", COMMIT
        )

    flattened = [part for args, _ in calls for part in args]
    assert "submodule" not in flattened


def test_git_timeout_is_killed_and_error_is_sanitized(tmp_path, fake_git):
    _calls, state = fake_git
    state["timeout"] = True

    with pytest.raises(PackageImportError, match="timed out") as failure:
        SkillPackageImporter(tmp_path / "packages").import_git(
            "https://example.com/private/repo.git", COMMIT
        )

    assert state["killed"] is True
    assert "example.com" not in str(failure.value)
    assert str(tmp_path) not in str(failure.value)


def test_concurrent_git_imports_publish_one_complete_package(tmp_path, fake_git):
    importer = SkillPackageImporter(tmp_path / "packages")

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(
            executor.map(
                lambda _index: importer.import_git(
                    "https://example.com/repo.git", COMMIT
                ),
                range(8),
            )
        )

    assert len({result.package_digest for result in results}) == 1
    published = [
        path
        for path in (tmp_path / "packages").iterdir()
        if not path.name.startswith(".")
    ]
    assert published == [results[0].package_dir]
    assert published[0].joinpath("SKILL.md").is_file()
    assert not list((tmp_path / "packages").glob(".git-import-*"))


def test_git_rejects_checked_out_links_using_zip_validation_pipeline(
    tmp_path, fake_git, monkeypatch
):
    if not hasattr(os, "symlink"):
        pytest.skip("symlinks unavailable")
    original_perform = FakeGitProcess._perform

    def perform_with_link(self):
        output = original_perform(self)
        if "checkout" in self.args:
            repository = Path(self.args[self.args.index("-C") + 1])
            try:
                os.symlink(repository / "SKILL.md", repository / "unsafe-link")
            except OSError as error:
                pytest.skip(f"symlinks unavailable: {error}")
        return output

    monkeypatch.setattr(FakeGitProcess, "_perform", perform_with_link)

    with pytest.raises(PackageImportError, match="links"):
        SkillPackageImporter(tmp_path / "packages").import_git(
            "https://example.com/repo.git", COMMIT
        )
