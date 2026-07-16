import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError

import pytest

from skill_runtime.contracts import SkillManifest
from skill_runtime.repository import SkillStateError, SQLiteSkillRepository


def manifest(version="1.0.0", description="Search approved documentation"):
    return SkillManifest.model_validate(
        {
            "skill_id": "search",
            "name": "Search",
            "version": version,
            "developer": "Example Inc.",
            "license": "MIT",
            "short_description": description,
            "detailed_description": description,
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
    )


def approve(repo, version="1.0.0"):
    repo.submit_for_approval("search", version)
    return repo.approve("search", version, actor_user_id="admin")


def test_stage_is_idempotent_and_reconstructs_an_immutable_record(tmp_path):
    repo = SQLiteSkillRepository(tmp_path / "app.sqlite3")
    original = manifest()

    first = repo.stage_version(
        original, package_digest="a" * 64, source={"type": "zip", "path": "skill.zip"}
    )
    second = repo.stage_version(
        original, package_digest="a" * 64, source={"path": "skill.zip", "type": "zip"}
    )

    assert first == second
    assert first.state == "STAGED"
    assert first.manifest == original
    assert first.source == {"path": "skill.zip", "type": "zip"}
    with pytest.raises(FrozenInstanceError):
        first.state = "APPROVED"


@pytest.mark.parametrize(
    ("changed_manifest", "digest", "source"),
    [
        (manifest(description="Changed"), "a" * 64, {"type": "zip"}),
        (manifest(), "b" * 64, {"type": "zip"}),
        (manifest(), "a" * 64, {"type": "git", "commit": "abc"}),
    ],
)
def test_same_skill_version_rejects_changed_manifest_digest_or_source(
    tmp_path, changed_manifest, digest, source
):
    repo = SQLiteSkillRepository(tmp_path / "app.sqlite3")
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with pytest.raises(SkillStateError, match="immutable"):
        repo.stage_version(changed_manifest, digest, source)


def test_closed_lifecycle_and_callable_manifest(tmp_path):
    repo = SQLiteSkillRepository(tmp_path / "app.sqlite3")
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    assert repo.submit_for_approval("search", "1.0.0").state == "PENDING_APPROVAL"
    approved = repo.approve("search", "1.0.0", "admin")
    assert approved.state == "APPROVED"
    assert repo.list_callable() == []
    assert repo.enable("search", "1.0.0", "admin").state == "ENABLED"
    assert repo.list_callable() == [manifest()]
    assert repo.disable("search", "1.0.0", "admin").state == "DISABLED"
    assert repo.list_callable() == []


@pytest.mark.parametrize(
    "operation",
    [
        lambda repo: repo.approve("search", "1.0.0", "admin"),
        lambda repo: repo.enable("search", "1.0.0", "admin"),
        lambda repo: repo.disable("search", "1.0.0", "admin"),
    ],
)
def test_forbidden_transitions_raise_state_error(tmp_path, operation):
    repo = SQLiteSkillRepository(tmp_path / "app.sqlite3")
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with pytest.raises(SkillStateError, match="STAGED"):
        operation(repo)


def test_rejected_is_terminal(tmp_path):
    repo = SQLiteSkillRepository(tmp_path / "app.sqlite3")
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})
    repo.submit_for_approval("search", "1.0.0")

    assert repo.reject("search", "1.0.0", "admin").state == "REJECTED"
    for operation in (
        lambda: repo.submit_for_approval("search", "1.0.0"),
        lambda: repo.approve("search", "1.0.0", "admin"),
        lambda: repo.enable("search", "1.0.0", "admin"),
    ):
        with pytest.raises(SkillStateError, match="REJECTED"):
            operation()


def test_approval_snapshots_actor_content_digest_package_and_permissions(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})
    approve(repo)

    with sqlite3.connect(database) as connection:
        row = connection.execute(
            """
            SELECT actor_user_id, approved_at, content_digest, package_digest,
                   permissions_json
            FROM skill_approvals
            """
        ).fetchone()
    assert row[0] == "admin"
    assert row[1].endswith("+00:00")
    assert len(row[2]) == 64
    assert row[3] == "a" * 64
    assert row[4] == '["filesystem:temp","network:none"]'


def test_enabling_new_version_atomically_disables_old_and_rollback_reactivates_it(tmp_path):
    repo = SQLiteSkillRepository(tmp_path / "app.sqlite3")
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})
    approve(repo)
    repo.enable("search", "1.0.0", "admin")
    repo.stage_version(manifest("2.0.0"), "b" * 64, {"type": "zip"})
    approve(repo, "2.0.0")

    repo.enable("search", "2.0.0", "admin")
    assert [(record.version, record.state) for record in repo.list_versions("search")] == [
        ("1.0.0", "DISABLED"),
        ("2.0.0", "ENABLED"),
    ]
    assert [item.version for item in repo.list_callable()] == ["2.0.0"]

    repo.rollback("search", "1.0.0", "admin")
    assert repo.get_version("search", "1.0.0").state == "ENABLED"
    assert repo.get_version("search", "2.0.0").state == "DISABLED"
    assert [item.version for item in repo.list_callable()] == ["1.0.0"]


def test_list_versions_has_bounded_pagination(tmp_path):
    repo = SQLiteSkillRepository(tmp_path / "app.sqlite3")
    for number in range(1, 4):
        repo.stage_version(manifest(f"{number}.0.0"), str(number) * 64, {"type": "zip"})

    assert [item.version for item in repo.list_versions("search", limit=2)] == [
        "1.0.0",
        "2.0.0",
    ]
    assert [item.version for item in repo.list_versions("search", limit=2, offset=2)] == [
        "3.0.0"
    ]
    with pytest.raises(ValueError, match="limit"):
        repo.list_versions("search", limit=0)
    with pytest.raises(ValueError, match="limit"):
        repo.list_versions("search", limit=501)


def test_invocations_and_execution_events_are_append_only(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    invocation = repo.append_invocation(
        "invoke-1", "search", "1.0.0", "user-1", {"query": "refunds"}
    )
    event = repo.append_execution_event(
        "event-1", "invoke-1", "STARTED", {"worker": "sandbox-1"}
    )
    assert invocation.invocation_id == "invoke-1"
    assert event.event_id == "event-1"
    with pytest.raises(SkillStateError, match="already exists"):
        repo.append_invocation("invoke-1", "search", "1.0.0", "user-2", {})
    with pytest.raises(SkillStateError, match="already exists"):
        repo.append_execution_event("event-1", "invoke-1", "FINISHED", {})

    with sqlite3.connect(database) as connection:
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("UPDATE skill_invocations SET user_id = 'other'")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("DELETE FROM skill_execution_events")


def test_records_persist_across_repository_instances(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})
    approve(repo)
    repo.enable("search", "1.0.0", "admin")

    loaded = SQLiteSkillRepository(database)
    assert loaded.get_version("search", "1.0.0").manifest == manifest()
    assert loaded.list_callable() == [manifest()]


def test_initialization_preserves_unrelated_tables_and_records_schema_version(tmp_path):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE unrelated (value TEXT NOT NULL)")
        connection.execute("INSERT INTO unrelated VALUES ('keep-me')")

    SQLiteSkillRepository(database)

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT value FROM unrelated").fetchone() == ("keep-me",)
        assert connection.execute(
            "SELECT version FROM skill_schema_migrations"
        ).fetchall() == [(1,)]
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


@pytest.mark.parametrize(
    ("table_name", "definition"),
    [
        ("skills", "skill_id TEXT PRIMARY KEY"),
        ("skill_versions", "skill_id TEXT NOT NULL, version TEXT NOT NULL"),
        ("skill_permissions", "skill_id TEXT NOT NULL"),
        ("skill_approvals", "approval_id INTEGER PRIMARY KEY"),
        ("skill_invocations", "invocation_id TEXT PRIMARY KEY"),
        ("skill_execution_events", "event_id TEXT PRIMARY KEY"),
        ("skill_schema_migrations", "version INTEGER PRIMARY KEY"),
    ],
)
def test_initialization_rejects_incompatible_owned_schema_before_stamping(
    tmp_path, table_name, definition
):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(f"CREATE TABLE {table_name} ({definition})")

    with pytest.raises(SkillStateError, match=table_name):
        SQLiteSkillRepository(database)

    with sqlite3.connect(database) as connection:
        migration = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='skill_schema_migrations'"
        ).fetchone()
    assert migration is None or table_name == "skill_schema_migrations"


def test_initialization_rejects_separate_foreign_keys_in_place_of_composite_key(tmp_path):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE skill_permissions (
                skill_id TEXT NOT NULL,
                version TEXT NOT NULL,
                permission TEXT NOT NULL,
                PRIMARY KEY (skill_id, version, permission),
                FOREIGN KEY (skill_id) REFERENCES skill_versions(skill_id)
                    ON DELETE CASCADE,
                FOREIGN KEY (version) REFERENCES skill_versions(version)
                    ON DELETE CASCADE
            )
            """
        )

    with pytest.raises(SkillStateError, match="skill_permissions"):
        SQLiteSkillRepository(database)


def test_concurrent_stage_is_idempotent_and_concurrent_enable_has_one_winner(tmp_path):
    database = tmp_path / "app.sqlite3"

    def stage_once():
        return SQLiteSkillRepository(database).stage_version(
            manifest(), "a" * 64, {"type": "zip"}
        )

    with ThreadPoolExecutor(max_workers=4) as executor:
        records = list(executor.map(lambda _: stage_once(), range(20)))
    assert {record.state for record in records} == {"STAGED"}

    repo = SQLiteSkillRepository(database)
    approve(repo)
    repo.stage_version(manifest("2.0.0"), "b" * 64, {"type": "zip"})
    approve(repo, "2.0.0")

    def enable(version):
        SQLiteSkillRepository(database).enable("search", version, "admin")

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(enable, ["1.0.0", "2.0.0"]))

    enabled = [record for record in repo.list_versions("search") if record.state == "ENABLED"]
    assert len(enabled) == 1
