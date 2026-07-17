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


def forge_subset_approval_state(database, target_state):
    """Simulate pre-hardening corruption while restoring canonical triggers."""
    with sqlite3.connect(database) as connection:
        trigger_names = (
            "skill_permissions_no_delete",
            "skill_approvals_valid_insert",
            "skill_versions_valid_state_transition",
        )
        trigger_sql = {
            name: connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                (name,),
            ).fetchone()[0]
            for name in trigger_names
        }
        connection.execute("DROP TRIGGER skill_permissions_no_delete")
        connection.execute(
            "DELETE FROM skill_permissions WHERE permission='network:none'"
        )
        connection.execute(trigger_sql["skill_permissions_no_delete"])
        connection.execute("DROP TRIGGER skill_approvals_valid_insert")
        connection.execute("DROP TRIGGER skill_versions_valid_state_transition")
        row = connection.execute(
            """
            SELECT content_digest, package_digest FROM skill_versions
            WHERE skill_id='search' AND version='1.0.0'
            """
        ).fetchone()
        connection.execute(
            """
            INSERT INTO skill_approvals(
                skill_id, version, actor_user_id, approved_at, content_digest,
                package_digest, permissions_json
            ) VALUES ('search', '1.0.0', 'admin', ?, ?, ?, ?)
            """,
            (
                "2026-07-16T00:00:00+00:00",
                row[0],
                row[1],
                '["filesystem:temp"]',
            ),
        )
        connection.execute(
            "UPDATE skill_versions SET state=? WHERE skill_id='search' AND version='1.0.0'",
            (target_state,),
        )
        connection.execute(trigger_sql["skill_approvals_valid_insert"])
        connection.execute(trigger_sql["skill_versions_valid_state_transition"])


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


def test_approval_rejects_manifest_identity_that_differs_from_row_keys(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO skills(skill_id, created_at) SELECT 'forged', created_at FROM skills"
        )
        connection.execute(
            """
            INSERT INTO skill_versions(
                skill_id, version, state, manifest_json, content_digest,
                package_digest, source_json, staged_at, updated_at
            )
            SELECT 'forged', version, state, manifest_json, content_digest,
                   package_digest, source_json, staged_at, updated_at
            FROM skill_versions WHERE skill_id='search' AND version='1.0.0'
            """
        )
        connection.execute(
            """
            INSERT INTO skill_permissions(skill_id, version, permission)
            SELECT 'forged', version, permission FROM skill_permissions
            WHERE skill_id='search' AND version='1.0.0'
            """
        )

    repo.submit_for_approval("forged", "1.0.0")
    with pytest.raises(SkillStateError, match="manifest identity"):
        repo.approve("forged", "1.0.0", "admin")


def test_approval_rejects_persisted_permissions_that_are_manifest_subset(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})
    with sqlite3.connect(database) as connection:
        trigger_sql = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type='trigger' AND name='skill_permissions_no_delete'
            """
        ).fetchone()[0]
        connection.execute("DROP TRIGGER skill_permissions_no_delete")
        connection.execute(
            "DELETE FROM skill_permissions WHERE permission='network:none'"
        )
        connection.execute(trigger_sql)

    repo.submit_for_approval("search", "1.0.0")
    with pytest.raises(SkillStateError, match="manifest permissions"):
        repo.approve("search", "1.0.0", "admin")


def test_enable_rejects_approved_version_with_subset_permission_snapshot(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})
    forge_subset_approval_state(database, "APPROVED")

    with pytest.raises(SkillStateError, match="manifest permissions"):
        repo.enable("search", "1.0.0", "admin")


def test_list_callable_excludes_enabled_version_with_subset_permissions(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})
    forge_subset_approval_state(database, "ENABLED")

    assert repo.list_callable() == []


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


@pytest.mark.parametrize(
    "replacement",
    [
        "CREATE INDEX uq_skill_enabled ON skill_versions(skill_id) WHERE state = 'ENABLED'",
        (
            "CREATE UNIQUE INDEX uq_skill_enabled ON skill_versions(version) "
            "WHERE state = 'ENABLED'"
        ),
        (
            "CREATE UNIQUE INDEX uq_skill_enabled ON skill_versions(skill_id) "
            "WHERE state IN ('ENABLED')"
        ),
        (
            "CREATE UNIQUE INDEX uq_skill_enabled ON skill_versions(skill_id) "
            "WHERE state = 'enabled'"
        ),
    ],
)
def test_initialization_rejects_incompatible_enabled_unique_index(tmp_path, replacement):
    database = tmp_path / "app.sqlite3"
    SQLiteSkillRepository(database)
    with sqlite3.connect(database) as connection:
        connection.execute("DROP INDEX uq_skill_enabled")
        connection.execute(replacement)

    with pytest.raises(SkillStateError, match="enabled uniqueness"):
        SQLiteSkillRepository(database)


def test_initialization_rejects_lifecycle_check_with_extra_state(tmp_path):
    source_database = tmp_path / "source.sqlite3"
    SQLiteSkillRepository(source_database)
    with sqlite3.connect(source_database) as connection:
        definition = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='skill_versions'"
        ).fetchone()[0]
    incompatible = definition.replace(
        "'DISABLED', 'REJECTED'", "'DISABLED', 'REJECTED', 'BROKEN'"
    )
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(incompatible)

    with pytest.raises(SkillStateError, match="skill_versions"):
        SQLiteSkillRepository(database)


def test_initialization_rejects_lowercase_lifecycle_literal(tmp_path):
    source_database = tmp_path / "source.sqlite3"
    SQLiteSkillRepository(source_database)
    with sqlite3.connect(source_database) as connection:
        definition = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='skill_versions'"
        ).fetchone()[0]
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(definition.replace("'STAGED'", "'staged'", 1))

    with pytest.raises(SkillStateError, match="lifecycle"):
        SQLiteSkillRepository(database)


def test_initialization_rejects_nocase_approval_snapshot_collation(tmp_path):
    source_database = tmp_path / "source.sqlite3"
    SQLiteSkillRepository(source_database)
    with sqlite3.connect(source_database) as connection:
        definition = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name='skill_approvals'"
        ).fetchone()[0]

    incompatible = definition.replace(
        "permissions_json TEXT NOT NULL",
        "permissions_json TEXT COLLATE NOCASE NOT NULL",
    )
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(incompatible)

    with pytest.raises(SkillStateError, match="skill_approvals"):
        SQLiteSkillRepository(database)


def test_initialization_ignores_lifecycle_check_spoofed_in_sql_comment(tmp_path):
    source_database = tmp_path / "source.sqlite3"
    SQLiteSkillRepository(source_database)
    with sqlite3.connect(source_database) as connection:
        definition = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='skill_versions'"
        ).fetchone()[0]
    expected_check = """CHECK (state IN (
                    'STAGED', 'PENDING_APPROVAL', 'APPROVED', 'ENABLED',
                    'DISABLED', 'REJECTED'
                ))"""
    incompatible = definition.replace(
        expected_check,
        "CHECK (state <> '') /* " + expected_check + " */",
    )
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(incompatible)

    with pytest.raises(SkillStateError, match="lifecycle"):
        SQLiteSkillRepository(database)


def test_initialization_rejects_lifecycle_check_spoofed_in_sql_string_literal(
    tmp_path,
):
    source_database = tmp_path / "source.sqlite3"
    SQLiteSkillRepository(source_database)
    with sqlite3.connect(source_database) as connection:
        definition = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='skill_versions'"
        ).fetchone()[0]
    expected_check = """CHECK (state IN (
                    'STAGED', 'PENDING_APPROVAL', 'APPROVED', 'ENABLED',
                    'DISABLED', 'REJECTED'
                ))"""
    incompatible = definition.replace(
        expected_check,
        "CHECK (state <> '') CHECK (source_json <> \"" + expected_check + "\")",
    )
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(incompatible)

    with pytest.raises(SkillStateError, match="lifecycle"):
        SQLiteSkillRepository(database)


def test_sqlite_rejects_direct_invalid_lifecycle_transition(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with sqlite3.connect(database) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="lifecycle transition"):
            connection.execute(
                """
                UPDATE skill_versions SET state = 'ENABLED'
                WHERE skill_id = 'search' AND version = '1.0.0'
                """
            )

    assert repo.get_version("search", "1.0.0").state == "STAGED"
    assert repo.list_callable() == []


def test_sqlite_rejects_version_inserted_outside_staged_state(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with sqlite3.connect(database) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="initial lifecycle state"):
            connection.execute(
                """
                INSERT INTO skill_versions(
                    skill_id, version, state, manifest_json, content_digest,
                    package_digest, source_json, staged_at, updated_at
                )
                SELECT skill_id, '2.0.0', 'ENABLED', manifest_json, content_digest,
                       package_digest, source_json, staged_at, updated_at
                FROM skill_versions WHERE skill_id = 'search' AND version = '1.0.0'
                """
            )


def test_sqlite_rejects_forged_approval_snapshot(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE skill_versions SET state = 'PENDING_APPROVAL'"
        )
        content_digest = connection.execute(
            "SELECT content_digest FROM skill_versions"
        ).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match="approval snapshot"):
            connection.execute(
                """
                INSERT INTO skill_approvals(
                    skill_id, version, actor_user_id, approved_at, content_digest,
                    package_digest, permissions_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "search",
                    "1.0.0",
                    "admin",
                    "2026-07-16T00:00:00+00:00",
                    content_digest,
                    "b" * 64,
                    '["filesystem:temp","network:none"]',
                ),
            )


def test_sqlite_requires_approval_snapshot_before_approved_state(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE skill_versions SET state = 'PENDING_APPROVAL'"
        )
        with pytest.raises(sqlite3.IntegrityError, match="approval snapshot"):
            connection.execute("UPDATE skill_versions SET state = 'APPROVED'")


def test_sqlite_requires_approval_snapshot_before_enabled_state(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with sqlite3.connect(database) as connection:
        trigger_sql = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'trigger' AND name = 'skill_versions_valid_state_transition'
            """
        ).fetchone()[0]
        connection.execute("DROP TRIGGER skill_versions_valid_state_transition")
        connection.execute("UPDATE skill_versions SET state = 'APPROVED'")
        connection.execute(trigger_sql)

        with pytest.raises(sqlite3.IntegrityError, match="approval snapshot"):
            connection.execute("UPDATE skill_versions SET state = 'ENABLED'")


def test_list_callable_excludes_enabled_version_without_matching_approval_snapshot(
    tmp_path,
):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with sqlite3.connect(database) as connection:
        trigger_sql = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'trigger' AND name = 'skill_versions_valid_state_transition'
            """
        ).fetchone()[0]
        connection.execute("DROP TRIGGER skill_versions_valid_state_transition")
        connection.execute("UPDATE skill_versions SET state = 'ENABLED'")
        connection.execute(trigger_sql)

    assert repo.list_callable() == []


@pytest.mark.parametrize(
    ("trigger_name", "table_name"),
    [
        ("skill_approvals_no_update", "skill_approvals"),
        ("skill_approvals_no_delete", "skill_approvals"),
        ("skill_approvals_no_replace", "skill_approvals"),
        ("skill_invocations_no_update", "skill_invocations"),
        ("skill_invocations_no_delete", "skill_invocations"),
        ("skill_invocations_no_replace", "skill_invocations"),
        ("skill_events_no_update", "skill_execution_events"),
        ("skill_events_no_delete", "skill_execution_events"),
        ("skill_events_no_replace", "skill_execution_events"),
        ("skill_versions_immutable_insert", "skill_versions"),
        ("skill_versions_immutable_update", "skill_versions"),
        ("skill_versions_no_delete", "skill_versions"),
        ("skill_permissions_valid_insert", "skill_permissions"),
        ("skill_permissions_no_update", "skill_permissions"),
        ("skill_permissions_no_delete", "skill_permissions"),
    ],
)
def test_initialization_rejects_same_name_noop_trigger(
    tmp_path, trigger_name, table_name
):
    database = tmp_path / "app.sqlite3"
    SQLiteSkillRepository(database)
    with sqlite3.connect(database) as connection:
        connection.execute(f"DROP TRIGGER IF EXISTS {trigger_name}")
        connection.execute(
            f"""
            CREATE TRIGGER {trigger_name}
            BEFORE DELETE ON {table_name} BEGIN SELECT 1; END
            """
        )

    with pytest.raises(SkillStateError, match=trigger_name):
        SQLiteSkillRepository(database)


def test_initialization_rejects_trigger_with_case_changed_quoted_literal(tmp_path):
    database = tmp_path / "app.sqlite3"
    SQLiteSkillRepository(database)
    with sqlite3.connect(database) as connection:
        trigger_sql = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type='trigger' AND name='skill_approvals_no_update'
            """
        ).fetchone()[0]
        connection.execute("DROP TRIGGER skill_approvals_no_update")
        connection.execute(
            trigger_sql.replace(
                "'skill approvals are append-only'",
                "'Skill approvals are append-only'",
            )
        )

    with pytest.raises(SkillStateError, match="skill_approvals_no_update"):
        SQLiteSkillRepository(database)


def test_sqlite_rejects_direct_version_content_and_identity_tampering(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        for statement in (
            "UPDATE skill_versions SET manifest_json = '{}'",
            "UPDATE skill_versions SET content_digest = 'b' || substr(content_digest, 2)",
            "UPDATE skill_versions SET package_digest = 'b' || substr(package_digest, 2)",
            "UPDATE skill_versions SET source_json = '{}'",
            "UPDATE skill_versions SET skill_id = 'changed'",
            "UPDATE skill_versions SET version = '2.0.0'",
            "UPDATE skill_versions SET staged_at = 'changed'",
            "DELETE FROM skill_versions",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                connection.execute(statement)

    assert repo.get_version("search", "1.0.0").manifest == manifest()


def test_sqlite_rejects_direct_permission_mutation_after_staging(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                """
                INSERT INTO skill_permissions(skill_id, version, permission)
                VALUES ('search', '1.0.0', 'tool:unexpected')
                """
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                "UPDATE skill_permissions SET permission = 'tool:changed'"
            )
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute("DELETE FROM skill_permissions")

    assert repo.get_version("search", "1.0.0").manifest.permissions == (
        "network:none",
        "filesystem:temp",
    )


def test_sqlite_keeps_approval_snapshot_append_only(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})
    approve(repo)

    with sqlite3.connect(database) as connection:
        for statement in (
            "UPDATE skill_approvals SET actor_user_id = 'other'",
            "DELETE FROM skill_approvals",
            """
            INSERT OR REPLACE INTO skill_approvals(
                approval_id, skill_id, version, actor_user_id, approved_at,
                content_digest, package_digest, permissions_json
            ) SELECT approval_id, skill_id, version, 'other', approved_at,
                     content_digest, package_digest, permissions_json
              FROM skill_approvals
            """,
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute(statement)


def test_sqlite_rejects_replace_of_immutable_version(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})

    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT * FROM skill_versions WHERE skill_id='search' AND version='1.0.0'"
        ).fetchone()
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute(
                """
                INSERT OR REPLACE INTO skill_versions(
                    skill_id, version, state, manifest_json, content_digest,
                    package_digest, source_json, staged_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row[0],
                    row[1],
                    row[2],
                    row[3],
                    "b" * 64,
                    row[5],
                    row[6],
                    row[7],
                    row[8],
                ),
            )

    assert repo.get_version("search", "1.0.0").manifest == manifest()


def test_sqlite_rejects_replace_of_append_only_invocation_and_event(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteSkillRepository(database)
    repo.stage_version(manifest(), "a" * 64, {"type": "zip"})
    repo.append_invocation(
        "invoke-1", "search", "1.0.0", "user-1", {"query": "refunds"}
    )

    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                """
                INSERT OR REPLACE INTO skill_invocations(
                    invocation_id, skill_id, version, user_id, request_json, created_at
                    ) VALUES ('invoke-1', 'search', '1.0.0', 'other', '{}', 'changed')
                    """
                )

    repo.append_execution_event(
        "event-1", "invoke-1", "STARTED", {"worker": "sandbox-1"}
    )
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                """
                INSERT OR REPLACE INTO skill_execution_events(
                    event_id, invocation_id, event_type, payload_json, created_at
                ) VALUES ('event-1', 'invoke-1', 'FINISHED', '{}', 'changed')
                """
            )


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
