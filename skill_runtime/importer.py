"""Safe, deterministic import of immutable Skill ZIP packages."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import unicodedata
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from pydantic import ValidationError
import yaml

from .contracts import SkillManifest


class PackageImportError(ValueError):
    """A package could not be imported without violating import policy."""


@dataclass(frozen=True, slots=True)
class ImportedSkillPackage:
    """Validated immutable package stored in content-addressed storage."""

    manifest: SkillManifest
    package_dir: Path
    package_digest: str
    content_digest: str

    @property
    def sha256(self) -> str:
        """Compatibility name for the canonical package digest."""
        return self.package_digest


@dataclass(frozen=True, slots=True)
class _Member:
    info: zipfile.ZipInfo
    path: PurePosixPath
    is_dir: bool


class SkillPackageImporter:
    """Validate and atomically store untrusted Skill ZIP archives."""

    MAX_FILES = 1_000
    MAX_ARCHIVE_ENTRIES = 2_000
    MAX_FILE_BYTES = 10 * 1024 * 1024
    MAX_TOTAL_BYTES = 50 * 1024 * 1024
    MAX_COMPRESSION_RATIO = 200
    _WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
    _WINDOWS_RESERVED = {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{number}" for number in range(1, 10)),
        *(f"lpt{number}" for number in range(1, 10)),
    }

    def __init__(self, package_root: str | os.PathLike[str]) -> None:
        self.package_root = Path(package_root).resolve()

    def import_zip(self, archive_path: str | os.PathLike[str]) -> ImportedSkillPackage:
        """Import one ZIP archive into ``packages/<canonical digest>``."""
        archive = Path(archive_path)
        self.package_root.mkdir(parents=True, exist_ok=True)
        staging: Path | None = None
        try:
            with zipfile.ZipFile(archive, "r") as source:
                members = self._validate_members(source)
                staging = Path(
                    tempfile.mkdtemp(prefix=".import-", dir=self.package_root)
                )
                self._extract(source, members, staging)
            manifest, canonical_manifest = self._load_manifest(staging)
            manifest_path = staging / "manifest.json"
            manifest_path.write_bytes(canonical_manifest)
            self._validate_staged_size(staging)
            content_digest = hashlib.sha256(canonical_manifest).hexdigest()
            package_digest = self._tree_digest(staging)
            destination = self.package_root / package_digest
            try:
                staging.rename(destination)
                staging = None
            except FileExistsError:
                if self._tree_digest(destination) != package_digest:
                    raise PackageImportError(
                        "content-addressed package storage is inconsistent"
                    )
            return ImportedSkillPackage(
                manifest=manifest,
                package_dir=destination,
                package_digest=package_digest,
                content_digest=content_digest,
            )
        except PackageImportError:
            raise
        except (
            EOFError,
            NotImplementedError,
            OSError,
            RuntimeError,
            UnicodeError,
            json.JSONDecodeError,
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
        ) as error:
            raise PackageImportError("invalid or unreadable ZIP package") from error
        finally:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)

    def _validate_members(self, source: zipfile.ZipFile) -> list[_Member]:
        members: list[_Member] = []
        seen: dict[str, bool] = {}
        files: set[str] = set()
        canonical_spellings: dict[str, str] = {}
        total_size = 0
        file_count = 0

        archive_entries = source.infolist()
        if len(archive_entries) > self.MAX_ARCHIVE_ENTRIES:
            raise PackageImportError("ZIP package contains too many entries")

        for info in archive_entries:
            path = self._safe_path(info.filename)
            is_dir = info.is_dir()
            self._validate_kind(info, is_dir)
            key = self._collision_key(path)
            for component_count in range(1, len(path.parts) + 1):
                prefix = PurePosixPath(*path.parts[:component_count])
                prefix_key = self._collision_key(prefix)
                spelling = prefix.as_posix()
                existing_spelling = canonical_spellings.get(prefix_key)
                if existing_spelling is not None and existing_spelling != spelling:
                    raise PackageImportError("duplicate normalized archive path")
                canonical_spellings.setdefault(prefix_key, spelling)
            if key in seen:
                raise PackageImportError("duplicate normalized archive path")
            for parent in path.parents:
                if parent == PurePosixPath("."):
                    continue
                if self._collision_key(parent) in files:
                    raise PackageImportError("archive path collides with a file")
            if not is_dir and any(existing.startswith(f"{key}/") for existing in seen):
                raise PackageImportError("archive directory collides with a file")
            seen[key] = is_dir
            if not is_dir:
                files.add(key)
                file_count += 1
                if file_count > self.MAX_FILES:
                    raise PackageImportError("ZIP package contains too many files")
                if info.file_size > self.MAX_FILE_BYTES:
                    raise PackageImportError("ZIP package file exceeds size limit")
                total_size += info.file_size
                if total_size > self.MAX_TOTAL_BYTES:
                    raise PackageImportError("ZIP package exceeds total size limit")
                if info.flag_bits & 0x1:
                    raise PackageImportError("encrypted ZIP entries are not supported")
                if self._is_suspicious_expansion(info):
                    raise PackageImportError(
                        "ZIP package has suspicious expansion ratio"
                    )
            members.append(_Member(info=info, path=path, is_dir=is_dir))

        skill_entries = [
            member
            for member in members
            if not member.is_dir and member.path == PurePosixPath("SKILL.md")
        ]
        if len(skill_entries) != 1:
            raise PackageImportError("package must contain exactly one root SKILL.md")
        return members

    def _safe_path(self, raw_name: str) -> PurePosixPath:
        if not raw_name or "\x00" in raw_name:
            raise PackageImportError("unsafe path in ZIP package")
        separated = unicodedata.normalize("NFC", raw_name.replace("\\", "/"))
        if (
            separated.startswith("/")
            or separated.startswith("//")
            or self._WINDOWS_DRIVE.match(separated)
        ):
            raise PackageImportError("unsafe path in ZIP package")

        parts: list[str] = []
        for part in separated.split("/"):
            if part in {"", "."}:
                continue
            if part == "..":
                raise PackageImportError("unsafe path in ZIP package")
            if part.endswith((" ", ".")) or ":" in part:
                raise PackageImportError("unsafe path in ZIP package")
            stem = part.split(".", maxsplit=1)[0].casefold()
            if stem in self._WINDOWS_RESERVED:
                raise PackageImportError("unsafe path in ZIP package")
            parts.append(part)
        if not parts:
            raise PackageImportError("unsafe path in ZIP package")
        return PurePosixPath(*parts)

    @staticmethod
    def _collision_key(path: PurePosixPath) -> str:
        return unicodedata.normalize("NFC", path.as_posix()).casefold()

    @staticmethod
    def _validate_kind(info: zipfile.ZipInfo, is_dir: bool) -> None:
        mode = info.external_attr >> 16
        file_type = stat.S_IFMT(mode)
        # ZIP has no portable hardlink entry type. Accepted regular members are
        # always copied into new files, and their link counts are checked before
        # hashing/publishing, so archive metadata can never create a hardlink.
        if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
            raise PackageImportError("links and special ZIP entries are not supported")
        if is_dir and file_type == stat.S_IFREG:
            raise PackageImportError("ZIP entry has inconsistent file type")
        if is_dir and info.file_size != 0:
            raise PackageImportError(
                "ZIP directory entry has inconsistent data payload"
            )
        if not is_dir and file_type == stat.S_IFDIR:
            raise PackageImportError("ZIP entry has inconsistent file type")

    def _is_suspicious_expansion(self, info: zipfile.ZipInfo) -> bool:
        if info.file_size == 0:
            return False
        if info.compress_size == 0:
            return True
        return info.file_size / info.compress_size > self.MAX_COMPRESSION_RATIO

    def _extract(
        self, source: zipfile.ZipFile, members: list[_Member], staging: Path
    ) -> None:
        actual_total = 0
        for member in members:
            destination = staging.joinpath(*member.path.parts)
            if member.is_dir:
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            actual_size = 0
            with (
                source.open(member.info, "r") as reader,
                destination.open("xb") as writer,
            ):
                actual_size = self._copy_bounded(reader, writer, member.info.file_size)
            if actual_size != member.info.file_size:
                raise PackageImportError("ZIP entry size does not match its metadata")
            actual_total += actual_size
            if actual_total > self.MAX_TOTAL_BYTES:
                raise PackageImportError("ZIP package exceeds total size limit")

    def _copy_bounded(
        self, reader: BinaryIO, writer: BinaryIO, declared_size: int
    ) -> int:
        copied = 0
        while chunk := reader.read(64 * 1024):
            copied += len(chunk)
            if copied > self.MAX_FILE_BYTES or copied > declared_size:
                raise PackageImportError("ZIP package file exceeds size limit")
            writer.write(chunk)
        return copied

    def _load_manifest(self, staging: Path) -> tuple[SkillManifest, bytes]:
        skill_path = staging / "SKILL.md"
        try:
            skill_text = skill_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise PackageImportError("root SKILL.md must be readable UTF-8") from error
        if not skill_text.strip():
            raise PackageImportError("root SKILL.md must not be empty")

        manifest_path = staging / "manifest.json"
        try:
            if manifest_path.is_file():
                payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            else:
                payload = self._manifest_from_frontmatter(skill_text)
            manifest = SkillManifest.model_validate(payload)
        except PackageImportError:
            raise
        except (
            OSError,
            UnicodeError,
            json.JSONDecodeError,
            ValidationError,
            yaml.YAMLError,
        ) as error:
            raise PackageImportError(
                "manifest.json does not satisfy the Skill contract"
            ) from error
        canonical = json.dumps(
            manifest.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        return manifest, canonical

    @staticmethod
    def _manifest_from_frontmatter(skill_text: str) -> dict[str, object]:
        lines = skill_text.splitlines()
        if not lines or lines[0].strip() != "---":
            raise PackageImportError(
                "package requires manifest.json or complete SKILL.md routing metadata"
            )
        try:
            closing = next(
                index
                for index, line in enumerate(lines[1:], start=1)
                if line.strip() == "---"
            )
        except StopIteration as error:
            raise PackageImportError(
                "SKILL.md frontmatter is not terminated"
            ) from error
        raw = yaml.safe_load("\n".join(lines[1:closing]))
        if not isinstance(raw, Mapping):
            raise PackageImportError("SKILL.md frontmatter must be an object")

        nested = raw.get("manifest")
        if nested is not None:
            if not isinstance(nested, Mapping):
                raise PackageImportError(
                    "SKILL.md manifest frontmatter must be an object"
                )
            payload = dict(nested)
        else:
            payload = dict(raw)

        description = payload.pop("description", None)
        if "short_description" not in payload and description is not None:
            payload["short_description"] = description
        body = "\n".join(lines[closing + 1 :]).strip()
        if "detailed_description" not in payload and body:
            payload["detailed_description"] = body

        mandatory_authored_fields = {
            "skill_id",
            "name",
            "version",
            "developer",
            "license",
            "short_description",
            "detailed_description",
            "when_to_use",
            "when_not_to_use",
            "input_schema",
            "output_schema",
            "entrypoint",
            "permissions",
        }
        missing = sorted(mandatory_authored_fields.difference(payload))
        if missing:
            raise PackageImportError(
                "SKILL.md is missing mandatory routing metadata: " + ", ".join(missing)
            )
        payload.setdefault("examples", [])
        payload.setdefault("negative_examples", [])
        payload.setdefault("resource_limits", {})
        return payload

    def _validate_staged_size(self, staging: Path) -> None:
        files = self._regular_files(staging)
        if len(files) > self.MAX_FILES:
            raise PackageImportError("ZIP package contains too many files")
        sizes = [path.lstat().st_size for path in files]
        if any(size > self.MAX_FILE_BYTES for size in sizes):
            raise PackageImportError("canonical package file exceeds size limit")
        if sum(sizes) > self.MAX_TOTAL_BYTES:
            raise PackageImportError("canonical package exceeds total size limit")

    @classmethod
    def _regular_files(cls, root: Path) -> list[Path]:
        files: list[Path] = []
        root_metadata = root.lstat()
        if cls._is_link(root_metadata):
            raise PackageImportError("stored packages must not contain links")
        if not stat.S_ISDIR(root_metadata.st_mode):
            raise PackageImportError("stored package root must be a directory")

        def visit(directory: Path) -> None:
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    # Path.lstat() preserves NTFS link counts; DirEntry.stat()
                    # reports zero for them on some Windows/Python builds.
                    metadata = path.lstat()
                    if cls._is_link(metadata):
                        raise PackageImportError(
                            "stored packages must not contain links"
                        )
                    if stat.S_ISDIR(metadata.st_mode):
                        visit(path)
                        continue
                    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                        raise PackageImportError(
                            "stored packages must not contain hardlinks or special files"
                        )
                    files.append(path)

        visit(root)
        return files

    @staticmethod
    def _is_link(metadata: os.stat_result) -> bool:
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        file_attributes = getattr(metadata, "st_file_attributes", 0)
        return stat.S_ISLNK(metadata.st_mode) or bool(
            reparse_flag and file_attributes & reparse_flag
        )

    @classmethod
    def _tree_digest(cls, root: Path) -> str:
        files = sorted(
            cls._regular_files(root),
            key=lambda path: path.relative_to(root).as_posix(),
        )
        digest = hashlib.sha256(b"skill-package-v1\0")
        for path in files:
            relative = path.relative_to(root).as_posix().encode("utf-8")
            digest.update(len(relative).to_bytes(8, "big"))
            digest.update(relative)
            size = path.lstat().st_size
            digest.update(size.to_bytes(8, "big"))
            with path.open("rb") as source:
                while chunk := source.read(64 * 1024):
                    digest.update(chunk)
        return digest.hexdigest()


__all__ = [
    "ImportedSkillPackage",
    "PackageImportError",
    "SkillPackageImporter",
]
