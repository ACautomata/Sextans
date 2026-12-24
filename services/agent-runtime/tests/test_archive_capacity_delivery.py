from __future__ import annotations

import pytest
from runtime_app.archive.capacity import ArchiveCapacityPolicy, ObjectCapacityExceeded
from runtime_app.archive.storage import MinioArchiveObjectStore
from runtime_app.config import Settings


def test_explicit_archive_capacity_blocks_new_writes_without_deleting() -> None:
    policy = ArchiveCapacityPolicy(warning_bytes=100, fail_closed_bytes=200)
    with pytest.raises(ObjectCapacityExceeded, match="warning_bytes=100"):
        policy.before_write(100)
    with pytest.raises(ObjectCapacityExceeded, match="fail_closed_bytes=200"):
        policy.before_write(200)
    policy.before_write(99)


def test_object_store_reports_used_bytes_without_expiry_or_removal() -> None:
    class Object:
        size = 75

    class Client:
        def list_objects(self, bucket, prefix="", recursive=False):
            assert bucket == "runtime-archive"
            assert prefix == "raw/"
            assert recursive is True
            return [Object(), Object()]

    store = MinioArchiveObjectStore(Client(), "runtime-archive")
    assert store.used_bytes() == 150


def test_capacity_settings_are_explicit_and_opt_in_fail_closed() -> None:
    settings = Settings.from_env(
        {
            "INTERNAL_JWT_SECRET": "test-secret",
            "ALLOW_DEV_DEFAULTS": "true",
            "ARCHIVE_WARNING_BYTES": "100",
            "ARCHIVE_FAIL_CLOSED_BYTES": "200",
        }
    )
    assert settings.archive_warning_bytes == 100
    assert settings.archive_fail_closed_bytes == 200


@pytest.mark.asyncio
async def test_readiness_requires_object_write_and_capacity() -> None:
    class Objects:
        def __init__(self):
            self.items = {}

        def put_sync(self, key, data):
            self.items[key] = data

        def get_sync(self, key):
            return self.items[key]

        def remove_sync(self, key):
            del self.items[key]

        def used_bytes(self):
            return 0

    from runtime_app.archive.readiness import ArchiveReadinessProbe

    objects = Objects()
    assert await ArchiveReadinessProbe(objects, ArchiveCapacityPolicy(100, 200)).ready()
    assert objects.items == {}
    objects.used_bytes = lambda: 100
    assert not await ArchiveReadinessProbe(objects, ArchiveCapacityPolicy(100, 200)).ready()


def test_session_archive_connection_uses_qualified_schema() -> None:
    settings = Settings.from_env({"INTERNAL_JWT_SECRET": "secret", "ALLOW_DEV_DEFAULTS": "true"})
    assert "search_path=session" in settings.conninfo("session")


def test_delivery_demo_binds_current_session_and_persisted_raw_reference() -> None:
    from langchain_core.messages import HumanMessage
    from runtime_app.demo import DemoScript
    from runtime_app.llm import ScriptedToolModel

    session = "01a2a6db-f4c9-7f68-b0e2-15d0e52c3003"
    turns = ScriptedToolModel(
        turns=DemoScript.delivery_turns(), turn_builder=DemoScript.delivery_turn
    )
    model = turns
    messages = [HumanMessage(content="完整恢复验收", id="input-one")]
    messages[0].additional_kwargs["raw_record_id"] = "01a2a6db-f4c9-7f68-b0e2-15d0e52c3004"
    from langchain_core.runnables.config import var_child_runnable_config

    token = var_child_runnable_config.set({"configurable": {"thread_id": session}})
    calls = []
    for _ in range(6):
        turn = model._turn_for(messages)
        messages.append(turn)
        calls.extend(turn.tool_calls)
        if turn.tool_calls:
            from langchain_core.messages import ToolMessage

            call = turn.tool_calls[0]
            messages.append(
                ToolMessage(content='{"ok":true}', tool_call_id=call["id"], name=call["name"])
            )
    var_child_runnable_config.reset(token)
    assert calls[0]["name"] == "activate_skill"
    assert calls[1]["name"] == "search_compounds"
    assert calls[2]["name"] == "memory_hot_note_update"
    assert calls[2]["args"]["session_id"] == session
    assert calls[2]["args"]["content"]["goal"]
    assert calls[3]["name"] == "create_teammate"
    assert "idempotency_key" not in calls[3]["args"]
    assert calls[3]["args"]["tools"] == ["search_compounds"]
    assert calls[4]["name"] == "memory_index_create"
    assert calls[4]["args"]["session_id"] == session
    refs = calls[4]["args"]["record_refs"]
    assert len(refs) == 1
    assert refs[0] == "01a2a6db-f4c9-7f68-b0e2-15d0e52c3004"
    assert calls[4]["args"]["idempotency_key"] == f"issue-124:{session}:input"


@pytest.mark.asyncio
async def test_staging_cleanup_rejects_final_and_deletes_only_staging_copy() -> None:
    from runtime_app.archive.storage import MinioArchiveObjectStore

    class Objects:
        def __init__(self):
            self.data = {"raw-staging/task/id/hash.json": b"complete fact"}

        def get_object(self, bucket, key):
            from io import BytesIO

            response = BytesIO(self.data[key])
            response.release_conn = lambda: None
            return response

        def put_object(self, bucket, key, body, length, content_type):
            self.data[key] = body.read()

        def remove_object(self, bucket, key):
            del self.data[key]

    objects = Objects()
    objects.bucket_exists = lambda bucket: True
    store = MinioArchiveObjectStore(objects, "runtime-archive")
    await store.discard_staging("raw-staging/task/id/hash.json")
    assert objects.data == {}
    objects.data["raw/task/id/hash.json"] = b"permanent fact"
    with pytest.raises(Exception, match="non-staging"):
        await store.discard_staging("raw/task/id/hash.json")
    assert objects.data == {"raw/task/id/hash.json": b"permanent fact"}


@pytest.mark.asyncio
async def test_reconciliation_lists_leaf_objects_not_minio_directory_markers() -> None:
    class Object:
        def __init__(self, name):
            self.object_name = name

    class Client:
        def list_objects(self, bucket, prefix="", recursive=False):
            assert recursive is True
            return [Object("raw-staging/tenant/task/id/hash.json")]

    store = MinioArchiveObjectStore(Client(), "runtime-archive")
    assert await store.list_keys("raw-staging/tenant/task/") == [
        "raw-staging/tenant/task/id/hash.json"
    ]


def test_dynamic_skill_tools_can_be_delegated_without_overriding_explicit_whitelist() -> None:
    from runtime_app.skills.activation import SkillActivationTools

    tools = SkillActivationTools(__import__("runtime_app.skills.registry", fromlist=["SkillRegistry"]).SkillRegistry.default())
    available = tools.available_for_delegation(
        ["molecule_screening"], ["create_teammate", "get_teammate"], None
    )
    assert "search_compounds" in available
    assert "create_teammate" in available
    assert tools.available_for_delegation(
        ["molecule_screening"], ["search_compounds"], ["search_compounds"]
    ) == ["search_compounds"]
