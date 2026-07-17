"""Safe, deterministic import of immutable Skill ZIP and pinned Git packages."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import unicodedata
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from urllib.parse import urlsplit

from pydantic import ValidationError
import yaml

from .contracts import SkillManifest


class PackageImportError(ValueError):
    """A package could not be imported without violating import policy."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """Safe YAML loader that refuses ambiguous duplicate mapping keys."""


def _construct_unique_mapping(
    loader: _UniqueKeyLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[object, object]:
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as error:
            raise PackageImportError("SKILL.md mapping keys must be scalar") from error
        if duplicate:
            raise PackageImportError("SKILL.md contains a duplicate mapping key")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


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


@dataclass(frozen=True, slots=True)
class _GitCommandResult:
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool


class SkillPackageImporter:
    """Validate and atomically store untrusted Skill package sources."""

    MAX_FILES = 1_000
    MAX_ARCHIVE_ENTRIES = 2_000
    MAX_FILE_BYTES = 10 * 1024 * 1024
    MAX_TOTAL_BYTES = 50 * 1024 * 1024
    MAX_COMPRESSION_RATIO = 200
    GIT_TIMEOUT_SECONDS = 60
    MAX_GIT_OUTPUT_BYTES = 1024 * 1024
    _FULL_COMMIT = re.compile(r"^[0-9a-f]{40}$")
    _VCS_DIRECTORIES = {".git", ".hg", ".svn", ".bzr", "cvs"}
    _VCS_FILES = {
        ".git",
        ".gitignore",
        ".gitattributes",
        ".gitmodules",
        ".lfsconfig",
        ".hgignore",
        ".hgtags",
        ".bzrignore",
    }
    _UNSAFE_WINDOWS_ATTRIBUTES = (
        0x0004  # FILE_ATTRIBUTE_SYSTEM
        | 0x0040  # FILE_ATTRIBUTE_DEVICE
        | 0x0200  # FILE_ATTRIBUTE_SPARSE_FILE
        | 0x0400  # FILE_ATTRIBUTE_REPARSE_POINT
        | 0x1000  # FILE_ATTRIBUTE_OFFLINE
        | 0x4000  # FILE_ATTRIBUTE_ENCRYPTED
        | 0x8000  # FILE_ATTRIBUTE_INTEGRITY_STREAM
    )
    _WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")
    # Win32 treats superscript 1, 2, and 3 as digits in COM/LPT device
    # aliases (for example COM¹.txt).  NFC and casefold intentionally leave
    # them unchanged, so normalize just these documented aliases before the
    # reserved-name comparison instead of broadly applying NFKC to filenames.
    _WINDOWS_DEVICE_DIGITS = str.maketrans({"¹": "1", "²": "2", "³": "3"})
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
            result = self._publish_staging(staging)
            staging = None
            return result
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
                try:
                    shutil.rmtree(staging)
                except OSError as error:
                    raise PackageImportError(
                        "could not clean partial Skill package"
                    ) from error

    def import_git(self, source_url: str, commit: str) -> ImportedSkillPackage:
        """Import exactly one commit from a non-interactive HTTPS Git source."""
        self._validate_git_source(source_url, commit)
        self.package_root.mkdir(parents=True, exist_ok=True)
        operation: Path | None = None
        try:
            operation = Path(
                tempfile.mkdtemp(prefix=".git-import-", dir=self.package_root)
            )
            repository = operation / "checkout"
            home = operation / "home"
            hooks = operation / "hooks"
            template = operation / "template"
            temporary = operation / "tmp"
            for directory in (home, hooks, template, temporary):
                directory.mkdir()

            environment = self._git_environment(home, temporary)
            prefix = self._git_prefix(hooks)
            self._run_git(
                [*prefix, "init", "--quiet", f"--template={template}", str(repository)],
                cwd=operation,
                environment=environment,
            )
            self._run_git(
                [*prefix, "-C", str(repository), "remote", "add", "origin", source_url],
                cwd=operation,
                environment=environment,
            )
            self._run_git(
                [
                    *prefix,
                    "-C",
                    str(repository),
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "--depth=1",
                    "origin",
                    commit,
                ],
                cwd=operation,
                environment=environment,
            )
            self._run_git(
                [
                    *prefix,
                    "-C",
                    str(repository),
                    "checkout",
                    "--quiet",
                    "--detach",
                    "--no-recurse-submodules",
                    "FETCH_HEAD",
                ],
                cwd=operation,
                environment=environment,
            )
            head = self._run_git(
                [*prefix, "-C", str(repository), "rev-parse", "--verify", "HEAD"],
                cwd=operation,
                environment=environment,
            )
            try:
                resolved_head = head.stdout.decode("ascii").strip()
            except UnicodeError as error:
                raise PackageImportError(
                    "Git checkout did not resolve to the pinned commit"
                ) from error
            if head.stdout_truncated or resolved_head != commit:
                raise PackageImportError(
                    "Git checkout did not resolve to the pinned commit"
                )

            index = self._run_git(
                [
                    *prefix,
                    "-C",
                    str(repository),
                    "ls-files",
                    "--stage",
                    "-z",
                ],
                cwd=operation,
                environment=environment,
            )
            if index.stdout_truncated:
                raise PackageImportError("Git package index exceeds the size limit")
            if any(
                entry.startswith(b"160000 ")
                for entry in index.stdout.split(b"\0")
                if entry
            ):
                raise PackageImportError("Git Skill packages must not use submodules")

            # Validate types before deleting metadata so a hostile checkout cannot
            # hide a link behind a directory name that we intend to remove.
            self._regular_files(repository)
            self._remove_vcs_metadata(repository)
            self._validate_filesystem_paths(repository)
            result = self._publish_staging(repository)
            operation_repository = operation / "checkout"
            if operation_repository.exists():
                raise PackageImportError("Git package publication was not atomic")
            return result
        except PackageImportError:
            raise
        except (OSError, RuntimeError, UnicodeError, ValueError) as error:
            raise PackageImportError("Git Skill package import failed") from error
        finally:
            if operation is not None:
                try:
                    shutil.rmtree(operation)
                except OSError as error:
                    raise PackageImportError(
                        "could not clean partial Git Skill package"
                    ) from error

    @classmethod
    def _validate_git_source(cls, source_url: str, commit: str) -> None:
        if not isinstance(commit, str) or cls._FULL_COMMIT.fullmatch(commit) is None:
            raise PackageImportError(
                "Git imports require an exact lowercase commit identifier"
            )
        if (
            not isinstance(source_url, str)
            or len(source_url) > 2_048
            or not source_url.startswith("https://")
            or source_url != source_url.strip()
            or any(ord(character) < 0x20 for character in source_url)
            or "\\" in source_url
        ):
            raise PackageImportError("Git imports require a safe HTTPS source")
        try:
            parsed = urlsplit(source_url)
            port = parsed.port
        except ValueError as error:
            raise PackageImportError(
                "Git imports require a safe HTTPS source"
            ) from error
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "@" in parsed.netloc
            or "%" in parsed.netloc
            or parsed.query
            or parsed.fragment
            or port == 0
        ):
            raise PackageImportError("Git imports require a safe HTTPS source")
        hostname = parsed.hostname.rstrip(".").casefold()
        if not hostname or hostname == "localhost" or hostname.endswith(".localhost"):
            raise PackageImportError("Git imports require a public HTTPS source")
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            try:
                hostname.encode("idna").decode("ascii")
            except UnicodeError as error:
                raise PackageImportError(
                    "Git imports require a public HTTPS source"
                ) from error
        else:
            if not address.is_global:
                raise PackageImportError("Git imports require a public HTTPS source")

    @staticmethod
    def _git_environment(home: Path, temporary: Path) -> dict[str, str]:
        environment = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home),
            "TMP": str(temporary),
            "TEMP": str(temporary),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "Never",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "LANG": "C",
            "LC_ALL": "C",
        }
        for name in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"):
            value = os.environ.get(name)
            if value:
                environment[name] = value
        return environment

    @staticmethod
    def _git_prefix(hooks: Path) -> list[str]:
        return [
            "git",
            "-c",
            "credential.helper=",
            "-c",
            "credential.interactive=never",
            "-c",
            "core.askPass=",
            "-c",
            "http.followRedirects=false",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.https.allow=always",
            "-c",
            "protocol.file.allow=never",
            "-c",
            f"core.hooksPath={hooks}",
            "-c",
            "submodule.recurse=false",
            "-c",
            "filter.lfs.required=false",
            "-c",
            "filter.lfs.smudge=cat",
            "-c",
            "filter.lfs.process=",
        ]

    def _run_git(
        self, args: list[str], *, cwd: Path, environment: dict[str, str]
    ) -> _GitCommandResult:
        try:
            process = subprocess.Popen(
                args,
                cwd=str(cwd),
                env=environment,
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
                start_new_session=True,
            )
        except OSError as error:
            raise PackageImportError("Git command could not be started") from error

        buffers = [bytearray(), bytearray()]
        truncated = [False, False]

        def drain(stream: BinaryIO, index: int) -> None:
            try:
                while chunk := stream.read(64 * 1024):
                    remaining = self.MAX_GIT_OUTPUT_BYTES - len(buffers[index])
                    if remaining > 0:
                        buffers[index].extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        truncated[index] = True
            except (OSError, ValueError):
                truncated[index] = True

        assert process.stdout is not None and process.stderr is not None
        readers = [
            threading.Thread(target=drain, args=(process.stdout, 0), daemon=True),
            threading.Thread(target=drain, args=(process.stderr, 1), daemon=True),
        ]
        for reader in readers:
            reader.start()
        timed_out = False
        try:
            return_code = process.wait(timeout=self.GIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            try:
                process.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                pass
            return_code = -1
        for reader in readers:
            reader.join(timeout=5)
        if any(reader.is_alive() for reader in readers):
            raise PackageImportError("Git command output could not be bounded")
        if timed_out:
            raise PackageImportError("Git command timed out")
        if return_code != 0:
            raise PackageImportError("Git command failed")
        return _GitCommandResult(
            stdout=bytes(buffers[0]),
            stderr=bytes(buffers[1]),
            stdout_truncated=truncated[0],
            stderr_truncated=truncated[1],
        )

    @classmethod
    def _remove_vcs_metadata(cls, root: Path) -> None:
        for directory, directory_names, file_names in os.walk(
            root, topdown=False, followlinks=False
        ):
            parent = Path(directory)
            for file_name in file_names:
                if file_name.casefold() in cls._VCS_FILES:
                    (parent / file_name).unlink()
            for directory_name in directory_names:
                if directory_name.casefold() in cls._VCS_DIRECTORIES:
                    shutil.rmtree(parent / directory_name)

    def _validate_filesystem_paths(self, root: Path) -> None:
        canonical_spellings: dict[str, str] = {}
        for path in self._regular_files(root):
            relative = path.relative_to(root).as_posix()
            safe = self._safe_path(relative)
            if safe.as_posix() != relative:
                raise PackageImportError("unsafe path in Skill package")
            for component_count in range(1, len(safe.parts) + 1):
                prefix = PurePosixPath(*safe.parts[:component_count])
                key = self._collision_key(prefix)
                spelling = prefix.as_posix()
                existing = canonical_spellings.get(key)
                if existing is not None and existing != spelling:
                    raise PackageImportError("duplicate normalized package path")
                canonical_spellings.setdefault(key, spelling)

    def _publish_staging(self, staging: Path) -> ImportedSkillPackage:
        manifest, canonical_manifest = self._load_manifest(staging)
        manifest_path = staging / "manifest.json"
        manifest_path.write_bytes(canonical_manifest)
        self._validate_staged_size(staging)
        content_digest = hashlib.sha256(canonical_manifest).hexdigest()
        package_digest = self._tree_digest(staging)
        destination = self.package_root / package_digest
        try:
            staging.rename(destination)
        except FileExistsError:
            if self._tree_digest(destination) != package_digest:
                raise PackageImportError(
                    "content-addressed package storage is inconsistent"
                )
            try:
                shutil.rmtree(staging)
            except OSError as error:
                raise PackageImportError(
                    "could not clean duplicate Skill package"
                ) from error
        return ImportedSkillPackage(
            manifest=manifest,
            package_dir=destination,
            package_digest=package_digest,
            content_digest=content_digest,
        )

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
            stem = (
                part.split(".", maxsplit=1)[0]
                .casefold()
                .translate(self._WINDOWS_DEVICE_DIGITS)
            )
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
        windows_attributes = info.external_attr & 0xFFFF
        if windows_attributes & SkillPackageImporter._UNSAFE_WINDOWS_ATTRIBUTES:
            raise PackageImportError(
                "unsafe Windows special attributes are not supported"
            )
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
                payload = json.loads(
                    manifest_path.read_text(encoding="utf-8"),
                    object_pairs_hook=self._unique_json_object,
                )
            else:
                payload = self._manifest_from_frontmatter(skill_text)
            manifest = SkillManifest.model_validate(payload)
            if manifest_path.is_file():
                self._validate_manifest_agreement(skill_text, manifest)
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
    def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise PackageImportError(
                    "manifest.json contains a duplicate object key"
                )
            result[key] = value
        return result

    @classmethod
    def _validate_manifest_agreement(
        cls, skill_text: str, manifest: SkillManifest
    ) -> None:
        metadata = cls._frontmatter_manifest_metadata(skill_text, required=False)
        if not metadata:
            return
        candidate_payload = manifest.model_dump(mode="json", by_alias=True)
        candidate_payload.update(metadata)
        try:
            candidate = SkillManifest.model_validate(candidate_payload)
        except ValidationError as error:
            raise PackageImportError("conflicting Skill routing metadata") from error
        if candidate != manifest:
            raise PackageImportError("conflicting Skill routing metadata")

    @classmethod
    def _manifest_from_frontmatter(cls, skill_text: str) -> dict[str, object]:
        payload = cls._frontmatter_manifest_metadata(skill_text, required=True)
        assert payload is not None
        lines = skill_text.splitlines()
        closing = cls._frontmatter_closing_line(lines)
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

    @classmethod
    def _frontmatter_manifest_metadata(
        cls, skill_text: str, *, required: bool
    ) -> dict[str, object] | None:
        lines = skill_text.splitlines()
        if not lines or lines[0].strip() != "---":
            if required:
                raise PackageImportError(
                    "package requires manifest.json or complete SKILL.md routing metadata"
                )
            return None
        closing = cls._frontmatter_closing_line(lines)
        raw = yaml.load(
            "\n".join(lines[1:closing]),
            Loader=_UniqueKeyLoader,
        )
        if not isinstance(raw, Mapping):
            raise PackageImportError("SKILL.md frontmatter must be an object")

        manifest_keys = {
            field.alias or name for name, field in SkillManifest.model_fields.items()
        }
        manifest_keys.add("description")
        nested = raw.get("manifest")
        top_level_metadata = {
            key: value for key, value in raw.items() if key in manifest_keys
        }
        if nested is not None:
            if not isinstance(nested, Mapping):
                raise PackageImportError(
                    "SKILL.md manifest frontmatter must be an object"
                )
            if top_level_metadata:
                raise PackageImportError("ambiguous Skill routing metadata")
            payload = dict(nested)
        else:
            payload = dict(top_level_metadata)

        description = payload.pop("description", None)
        if description is not None:
            authored_short = payload.get("short_description")
            if authored_short is not None and authored_short != description:
                raise PackageImportError("ambiguous Skill routing metadata")
            payload.setdefault("short_description", description)
        return payload

    @staticmethod
    def _frontmatter_closing_line(lines: list[str]) -> int:
        try:
            return next(
                index
                for index, line in enumerate(lines[1:], start=1)
                if line.strip() == "---"
            )
        except StopIteration as error:
            raise PackageImportError(
                "SKILL.md frontmatter is not terminated"
            ) from error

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
