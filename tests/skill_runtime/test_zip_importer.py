import hashlib
import json
import os
import shutil
import stat
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from skill_runtime.importer import PackageImportError, SkillPackageImporter


def valid_manifest(**overrides):
    manifest = {
        "skill_id": "search",
        "name": "Search",
        "version": "1.0.0",
        "developer": "Example Inc.",
        "license": "MIT",
        "short_description": "Search approved documentation",
        "detailed_description": "Searches only approved documentation.",
        "when_to_use": ["The user asks a documented question"],
        "when_not_to_use": ["The user asks for private data"],
        "examples": ["Find the refund policy"],
        "negative_examples": ["Read another user's account"],
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        "output_schema": {
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
            "additionalProperties": False,
        },
        "entrypoint": "search:run",
        "permissions": ["network:none", "filesystem:temp"],
        "resource_limits": {},
    }
    manifest.update(overrides)
    return manifest


def valid_frontmatter_skill():
    frontmatter = valid_manifest()
    frontmatter["description"] = frontmatter.pop("short_description")
    frontmatter.pop("detailed_description")
    return (
        "---\n"
        + yaml.safe_dump(frontmatter, sort_keys=False)
        + "---\n# Search\n\nSearches only approved documentation.\n"
    )


def build_zip(path: Path, entries, *, compression=zipfile.ZIP_DEFLATED):
    with zipfile.ZipFile(path, "w", compression=compression) as archive:
        for name, value in entries:
            if isinstance(name, zipfile.ZipInfo):
                archive.writestr(name, value)
            else:
                archive.writestr(name, value)
    return path


def build_valid_zip(tmp_path: Path, *, manifest=None, skill_md=None, extra=()):
    manifest = valid_manifest() if manifest is None else manifest
    skill_md = "# Search\n\nUse approved sources.\n" if skill_md is None else skill_md
    entries = [
        ("SKILL.md", skill_md.encode()),
        ("manifest.json", json.dumps(manifest).encode()),
        ("search.py", b"def run(arguments):\n    return {'answer': 'ok'}\n"),
        *extra,
    ]
    return build_zip(tmp_path / "skill.zip", entries)


def test_importer_contract_is_available_from_skill_runtime_package():
    import skill_runtime

    assert skill_runtime.SkillPackageImporter is SkillPackageImporter
    assert skill_runtime.PackageImportError is PackageImportError


def test_zip_is_canonicalized_stored_by_digest_and_idempotent(tmp_path):
    archive = build_valid_zip(tmp_path)
    importer = SkillPackageImporter(tmp_path / "packages")

    first = importer.import_zip(archive)
    second = importer.import_zip(archive)

    assert first == second
    assert first.package_dir == tmp_path / "packages" / first.sha256
    assert first.package_digest == first.sha256
    assert first.package_dir.joinpath("SKILL.md").is_file()
    assert first.manifest.skill_id == "search"
    canonical_manifest = first.package_dir.joinpath("manifest.json").read_bytes()
    assert (
        canonical_manifest
        == json.dumps(
            first.manifest.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )
    assert first.content_digest == hashlib.sha256(canonical_manifest).hexdigest()
    assert len(first.package_digest) == 64
    assert not list((tmp_path / "packages").glob(".import-*"))


@pytest.mark.parametrize(
    "name",
    [
        "../escape.py",
        "nested/../../escape.py",
        "/absolute.py",
        "C:/windows.py",
        "C:\\windows.py",
        "\\\\server\\share\\payload.py",
        "//server/share/payload.py",
    ],
)
def test_zip_rejects_unsafe_paths_without_writing_outside_storage(tmp_path, name):
    archive = build_valid_zip(tmp_path, extra=[(name, b"bad")])
    storage = tmp_path / "safe" / "packages"

    with pytest.raises(PackageImportError, match="unsafe path"):
        SkillPackageImporter(storage).import_zip(archive)

    assert not (tmp_path / "escape.py").exists()
    assert not list(storage.glob("[0-9a-f]" * 64)) if storage.exists() else True


@pytest.mark.parametrize(
    "entries",
    [
        [("payload.py", b"one"), ("PAYLOAD.py", b"two")],
        [("payload.py", b"one"), ("./payload.py", b"two")],
        [("caf\u00e9.py", b"one"), ("cafe\u0301.py", b"two")],
        [("module", b"file"), ("module/run.py", b"nested")],
        [("module/run.py", b"nested"), ("module", b"file")],
        [("Module/one.py", b"one"), ("module/two.py", b"two")],
    ],
)
def test_zip_rejects_windows_safe_canonical_and_file_directory_collisions(
    tmp_path, entries
):
    archive = build_valid_zip(tmp_path, extra=entries)

    with pytest.raises(PackageImportError, match="duplicate|collides"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)


@pytest.mark.parametrize(
    "name",
    [
        "payload.py.",
        "payload.py ",
        "payload.py:stream",
        "CON",
        "aux.txt",
        "COM¹.txt",
        "com²",
        "LPT³.log",
        "nested/Com³.txt",
    ],
)
def test_zip_rejects_windows_unsafe_names(tmp_path, name):
    archive = build_valid_zip(tmp_path, extra=[(name, b"bad")])

    with pytest.raises(PackageImportError, match="unsafe path"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)


def test_zip_does_not_over_normalize_non_device_superscripts(tmp_path):
    archive = build_valid_zip(tmp_path, extra=[("COM⁴.txt", b"ordinary")])

    imported = SkillPackageImporter(tmp_path / "packages").import_zip(archive)

    assert (imported.package_dir / "COM⁴.txt").read_bytes() == b"ordinary"


@pytest.mark.parametrize(
    "file_type",
    [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR, stat.S_IFBLK, stat.S_IFSOCK],
)
def test_zip_rejects_links_and_special_entries(tmp_path, file_type):
    special = zipfile.ZipInfo("special")
    special.create_system = 3
    special.external_attr = (file_type | 0o777) << 16
    archive = build_valid_zip(tmp_path, extra=[(special, b"target")])

    with pytest.raises(PackageImportError, match="links and special"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)


@pytest.mark.parametrize(
    "windows_attribute",
    [
        0x0004,  # FILE_ATTRIBUTE_SYSTEM
        0x0040,  # FILE_ATTRIBUTE_DEVICE
        0x0200,  # FILE_ATTRIBUTE_SPARSE_FILE
        0x0400,  # FILE_ATTRIBUTE_REPARSE_POINT
        0x1000,  # FILE_ATTRIBUTE_OFFLINE
        0x4000,  # FILE_ATTRIBUTE_ENCRYPTED
        0x8000,  # FILE_ATTRIBUTE_INTEGRITY_STREAM
    ],
)
def test_zip_rejects_unsafe_windows_special_attributes(
    tmp_path, windows_attribute
):
    special = zipfile.ZipInfo("special.txt")
    special.create_system = 0
    special.external_attr = windows_attribute
    archive = build_valid_zip(tmp_path, extra=[(special, b"payload")])

    with pytest.raises(PackageImportError, match="Windows.*attributes"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)


def test_zip_requires_one_nonempty_utf8_root_skill_file(tmp_path):
    importer = SkillPackageImporter(tmp_path / "packages")
    archive = build_zip(
        tmp_path / "missing.zip",
        [
            ("nested/SKILL.md", b"# Nested"),
            ("manifest.json", json.dumps(valid_manifest()).encode()),
        ],
    )
    with pytest.raises(PackageImportError, match="root SKILL.md"):
        importer.import_zip(archive)

    empty = build_valid_zip(tmp_path, skill_md="")
    with pytest.raises(PackageImportError, match="must not be empty"):
        importer.import_zip(empty)

    invalid_utf8 = build_valid_zip(tmp_path, skill_md="placeholder")
    with zipfile.ZipFile(invalid_utf8, "w") as package:
        package.writestr("SKILL.md", b"\xff\xfe")
        package.writestr("manifest.json", json.dumps(valid_manifest()))
    with pytest.raises(PackageImportError, match="readable UTF-8"):
        importer.import_zip(invalid_utf8)


def test_zip_generates_manifest_from_authored_skill_frontmatter(tmp_path):
    archive = build_zip(
        tmp_path / "frontmatter.zip",
        [
            ("SKILL.md", valid_frontmatter_skill().encode()),
            ("search.py", b"def run(arguments): return {}"),
        ],
    )

    result = SkillPackageImporter(tmp_path / "packages").import_zip(archive)

    assert result.manifest.short_description == "Search approved documentation"
    assert result.manifest.detailed_description == (
        "# Search\n\nSearches only approved documentation."
    )
    assert result.package_dir.joinpath("manifest.json").is_file()


def test_frontmatter_generation_refuses_to_invent_routing_metadata(tmp_path):
    archive = build_zip(
        tmp_path / "underspecified.zip",
        [
            (
                "SKILL.md",
                b"---\nskill_id: vague\nname: Vague\nversion: 1.0.0\n"
                b"developer: Example\nlicense: MIT\ndescription: Does things\n---\nBody\n",
            )
        ],
    )

    with pytest.raises(PackageImportError, match="routing metadata|Skill contract"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)


def test_manifest_must_be_a_strict_skill_manifest(tmp_path):
    invalid = valid_manifest()
    invalid.pop("when_not_to_use")
    archive = build_valid_zip(tmp_path, manifest=invalid)

    with pytest.raises(PackageImportError, match="Skill contract"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)


def test_manifest_rejects_duplicate_json_keys_at_any_depth(tmp_path):
    payload = json.dumps(valid_manifest(), separators=(",", ":"))
    payload = payload.replace(
        '"properties":{"query":{"type":"string"}}',
        '"properties":{"query":{"type":"string","type":"integer"}}',
        1,
    )
    archive = build_zip(
        tmp_path / "duplicate-key.zip",
        [
            ("SKILL.md", b"# Search\n"),
            ("manifest.json", payload.encode()),
            ("search.py", b"def run(arguments): return {}"),
        ],
    )

    with pytest.raises(PackageImportError, match="duplicate.*key"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)


def test_manifest_and_skill_routing_metadata_must_agree(tmp_path):
    agreeing_skill = (
        "---\n"
        "skill_id: search\n"
        "when_to_use:\n"
        "  - The user asks a documented question\n"
        "---\n"
        "# Search\n"
    )
    agreeing = build_valid_zip(tmp_path, skill_md=agreeing_skill)
    result = SkillPackageImporter(tmp_path / "agreeing").import_zip(agreeing)
    assert result.manifest.skill_id == "search"

    conflicting_skill = agreeing_skill.replace(
        "The user asks a documented question", "The user asks for private data"
    )
    conflicting = build_valid_zip(tmp_path, skill_md=conflicting_skill)
    with pytest.raises(PackageImportError, match="conflicting.*metadata"):
        SkillPackageImporter(tmp_path / "conflicting").import_zip(conflicting)


def test_skill_frontmatter_rejects_ambiguous_manifest_sources(tmp_path):
    skill_text = (
        "---\n"
        "skill_id: other\n"
        "manifest:\n"
        "  skill_id: search\n"
        "---\n"
        "# Search\n"
    )
    archive = build_valid_zip(tmp_path, skill_md=skill_text)

    with pytest.raises(PackageImportError, match="ambiguous.*metadata"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)


def test_skill_frontmatter_rejects_duplicate_routing_keys(tmp_path):
    skill_text = (
        "---\n"
        "skill_id: search\n"
        "skill_id: other\n"
        "---\n"
        "# Search\n"
    )
    archive = build_valid_zip(tmp_path, skill_md=skill_text)

    with pytest.raises(PackageImportError, match="duplicate.*key"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)


def test_zip_enforces_file_count_and_expansion_limits(tmp_path):
    entries = [(f"files/{index}.txt", b"x") for index in range(1_001)]
    archive = build_valid_zip(tmp_path, extra=entries)
    with pytest.raises(PackageImportError, match="too many files"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)

    compressed = build_valid_zip(
        tmp_path,
        extra=[("compressed.bin", b"\x00" * (1024 * 1024))],
    )
    with pytest.raises(PackageImportError, match="suspicious expansion"):
        SkillPackageImporter(tmp_path / "other-packages").import_zip(compressed)


def test_generated_manifest_is_included_in_final_file_count_limit(tmp_path):
    archive = build_zip(
        tmp_path / "frontmatter.zip",
        [
            ("SKILL.md", valid_frontmatter_skill().encode()),
            ("search.py", b"def run(arguments): return {}"),
        ],
    )
    importer = SkillPackageImporter(tmp_path / "packages")
    importer.MAX_FILES = 2

    with pytest.raises(PackageImportError, match="too many files"):
        importer.import_zip(archive)


def test_archive_directory_metadata_is_bounded(tmp_path):
    directory = zipfile.ZipInfo("empty/")
    archive = build_valid_zip(tmp_path, extra=[(directory, b"")])
    importer = SkillPackageImporter(tmp_path / "packages")
    importer.MAX_ARCHIVE_ENTRIES = 3

    with pytest.raises(PackageImportError, match="too many entries"):
        importer.import_zip(archive)


def test_directory_entry_cannot_hide_a_data_payload(tmp_path):
    directory = zipfile.ZipInfo("hidden/")
    archive = build_valid_zip(tmp_path, extra=[(directory, b"hidden payload")])

    with pytest.raises(PackageImportError, match="inconsistent"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)


def test_zip_enforces_declared_per_file_and_total_uncompressed_limits(tmp_path):
    per_file = build_valid_zip(
        tmp_path,
        extra=[("large.bin", b"x" * (10 * 1024 * 1024 + 1))],
    )
    with pytest.raises(PackageImportError, match="file exceeds"):
        SkillPackageImporter(tmp_path / "packages").import_zip(per_file)

    total_archive = build_valid_zip(
        tmp_path,
        extra=[("one.bin", b"123456"), ("two.bin", b"123456")],
    )
    importer = SkillPackageImporter(tmp_path / "other-packages")
    importer.MAX_TOTAL_BYTES = 10
    with pytest.raises(PackageImportError, match="total size"):
        importer.import_zip(total_archive)


def test_invalid_or_truncated_zip_is_rejected_without_partial_package(tmp_path):
    archive = build_valid_zip(tmp_path)
    truncated = tmp_path / "truncated.zip"
    truncated.write_bytes(archive.read_bytes()[:-20])
    package_root = tmp_path / "packages"

    with pytest.raises(PackageImportError, match="invalid or unreadable"):
        SkillPackageImporter(package_root).import_zip(truncated)

    assert not list(package_root.iterdir())


def test_import_failure_removes_partial_staging_directory(tmp_path):
    invalid = valid_manifest()
    invalid.pop("when_to_use")
    archive = build_valid_zip(tmp_path, manifest=invalid)
    package_root = tmp_path / "packages"

    with pytest.raises(PackageImportError, match="Skill contract"):
        SkillPackageImporter(package_root).import_zip(archive)

    assert not list(package_root.glob(".import-*"))


def test_import_surfaces_sanitized_error_when_partial_cleanup_fails(
    monkeypatch, tmp_path
):
    invalid = valid_manifest()
    invalid.pop("when_to_use")
    archive = build_valid_zip(tmp_path, manifest=invalid)
    package_root = tmp_path / "packages"

    def fail_cleanup(path, **_kwargs):
        raise OSError("sensitive operating-system cleanup detail")

    monkeypatch.setattr(shutil, "rmtree", fail_cleanup)

    with pytest.raises(
        PackageImportError, match="could not clean partial Skill package"
    ) as failure:
        SkillPackageImporter(package_root).import_zip(archive)

    assert "sensitive operating-system cleanup detail" not in str(failure.value)


def test_zip_with_unsupported_compression_is_rejected_as_invalid(tmp_path):
    archive = build_valid_zip(tmp_path)
    raw = bytearray(archive.read_bytes())
    local_header = raw.find(b"PK\x03\x04")
    central_header = raw.find(b"PK\x01\x02")
    assert local_header >= 0 and central_header >= 0
    raw[local_header + 8 : local_header + 10] = (99).to_bytes(2, "little")
    raw[central_header + 10 : central_header + 12] = (99).to_bytes(2, "little")
    unsupported = tmp_path / "unsupported.zip"
    unsupported.write_bytes(raw)

    with pytest.raises(PackageImportError, match="invalid or unreadable"):
        SkillPackageImporter(tmp_path / "packages").import_zip(unsupported)


def test_canonical_digest_ignores_zip_order_metadata_and_json_formatting(tmp_path):
    first_archive = build_valid_zip(tmp_path)
    first = SkillPackageImporter(tmp_path / "packages").import_zip(first_archive)
    second_archive = tmp_path / "second.zip"
    entries = [
        ("search.py", b"def run(arguments):\n    return {'answer': 'ok'}\n"),
        ("manifest.json", json.dumps(valid_manifest(), indent=4).encode()),
        ("SKILL.md", b"# Search\n\nUse approved sources.\n"),
    ]
    with zipfile.ZipFile(
        second_archive, "w", compression=zipfile.ZIP_STORED
    ) as package:
        for index, (name, value) in enumerate(entries):
            info = zipfile.ZipInfo(name, date_time=(2020 + index, 1, 1, 0, 0, 0))
            package.writestr(info, value)

    second = SkillPackageImporter(tmp_path / "packages").import_zip(second_archive)

    assert first.package_digest == second.package_digest
    assert first.package_dir == second.package_dir


def test_concurrent_identical_imports_publish_one_complete_package(tmp_path):
    archive = build_valid_zip(tmp_path)
    importer = SkillPackageImporter(tmp_path / "packages")

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: importer.import_zip(archive), range(24)))

    assert len({result.package_digest for result in results}) == 1
    published = [
        path
        for path in (tmp_path / "packages").iterdir()
        if not path.name.startswith(".")
    ]
    assert published == [results[0].package_dir]
    assert published[0].joinpath("SKILL.md").is_file()
    assert not list((tmp_path / "packages").glob(".import-*"))


def test_existing_content_addressed_package_with_external_hardlink_is_rejected(
    tmp_path,
):
    archive = build_valid_zip(tmp_path)
    importer = SkillPackageImporter(tmp_path / "packages")
    imported = importer.import_zip(archive)
    external_link = tmp_path / "external-hardlink.py"
    try:
        os.link(imported.package_dir / "search.py", external_link)
    except OSError as error:
        pytest.skip(f"hardlinks are not available on this filesystem: {error}")

    with pytest.raises(PackageImportError, match="links|inconsistent"):
        importer.import_zip(archive)


def test_content_addressed_root_is_checked_before_scanning(monkeypatch, tmp_path):
    archive = build_valid_zip(tmp_path)
    importer = SkillPackageImporter(tmp_path / "packages")
    imported = importer.import_zip(archive)
    original_lstat = Path.lstat

    def fake_lstat(path, *args, **kwargs):
        if path == imported.package_dir:
            return SimpleNamespace(
                st_mode=stat.S_IFLNK | 0o777,
                st_file_attributes=0,
                st_nlink=1,
            )
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", fake_lstat)

    with pytest.raises(PackageImportError, match="links"):
        importer.import_zip(archive)
