from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from langchain_core.messages import AIMessage
from langchain_core.runnables.config import var_child_runnable_config

from runtime.app.memory import names

ToolFn = Callable[[dict[str, Any]], Any]

DEMO_SCRIPTS = (
    "review_demo",
    "async_demo",
    "compound_demo",
    "molecule_demo",
    "knowledge_demo",
    "formulation_demo",
    "material_demo",
    "delivery_demo",
)


class DemoScriptLibrary:
    """Scripted turns and tools used only by explicit demo/dev-script modes."""

    TURN_BUILDERS = {
        "review_demo": "review_turns",
        "async_demo": "async_turns",
        "compound_demo": "compound_turns",
        "molecule_demo": "molecule_turns",
        "knowledge_demo": "knowledge_turns",
        "formulation_demo": "formulation_turns",
        "material_demo": "material_turns",
        "delivery_demo": "delivery_turns",
    }

    def turns_for(self, script: str) -> list[AIMessage] | None:
        builder = self.TURN_BUILDERS.get(script)
        if builder is None:
            return None
        return getattr(self, builder)()

    def tools_for(self, script: str) -> dict[str, ToolFn]:
        """Demo tools are registered only for the explicit review_demo script."""
        if script == "review_demo":
            return {"compute_properties": self.compute_properties}
        return {}

    def async_turns(self) -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "compute_properties",
                        "args": {"smiles": ["CCO"]},
                        "id": "call-async-demo",
                    }
                ],
            ),
            AIMessage(content="确定性异步核验已完成，计算结果为 42。"),
        ]

    def compute_properties(self, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "results": [
                {"smiles": smiles, "mw": 100.0 + index}
                for index, smiles in enumerate(args.get("smiles", []))
            ],
        }

    def molecule_turns(self) -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "rank_candidates",
                        "args": {
                            "candidates": [
                                {
                                    "molecule_id": "M-001",
                                    "name": "1,3-丙烷磺酸内酯",
                                    "smiles": "O=S1(=O)CCCO1",
                                },
                                {
                                    "molecule_id": "M-002",
                                    "name": "碳酸乙烯酯",
                                    "smiles": "C1COC(=O)O1",
                                },
                                {
                                    "molecule_id": "M-003",
                                    "name": "氟代碳酸乙烯酯",
                                    "smiles": "O=C1OCC(F)O1",
                                },
                            ],
                            "criteria": {
                                "weights": {"homo_ev": -1.0, "lumo_ev": 1.0, "logp": -0.5},
                                "top_k": 3,
                            },
                        },
                        "id": "call-molecule-demo",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "publish_ranked_candidates",
                        "args": {
                            "candidates": [
                                {
                                    "molecule_id": "M-001",
                                    "name": "1,3-丙烷磺酸内酯",
                                    "smiles": "O=S1(=O)CCCO1",
                                },
                                {
                                    "molecule_id": "M-002",
                                    "name": "碳酸乙烯酯",
                                    "smiles": "C1COC(=O)O1",
                                },
                                {
                                    "molecule_id": "M-003",
                                    "name": "氟代碳酸乙烯酯",
                                    "smiles": "O=C1OCC(F)O1",
                                },
                            ],
                            "criteria": {
                                "weights": {"homo_ev": -1.0, "lumo_ev": 1.0, "logp": -0.5},
                                "top_k": 3,
                            },
                        },
                        "id": "call-molecule-publish",
                    }
                ],
            ),
            AIMessage(
                content=(
                    "已按 HOMO/LUMO 能级与 logP 对候选分子完成排序，"
                    "请审阅候选分子产物卡片并确认、编辑或拒绝。"
                )
            ),
        ]

    def compound_turns(self) -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "碳酸乙烯酯", "top_k": 5},
                        "id": "call-compound-demo",
                    }
                ],
            ),
            AIMessage(content="已从化合物库检索到相关化合物，并整理了候选清单。"),
        ]

    def formulation_turns(self) -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "validate_formulation",
                        "args": {
                            "components": [
                                {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                            ],
                            "process_params": {
                                "temperature_c": 45,
                                "water_content_ppm": 12,
                                "flash_point_c": 30,
                            },
                            "name": "高镍三元电解液候选配方 A",
                        },
                        "id": "call-formulation-validate",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "validate_and_publish_formulation",
                        "args": {
                            "components": [
                                {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                            ],
                            "process_params": {
                                "temperature_c": 45,
                                "water_content_ppm": 12,
                                "flash_point_c": 30,
                            },
                            "name": "高镍三元电解液候选配方 A",
                        },
                        "id": "call-formulation-publish",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "find_similar_formulations",
                        "args": {
                            "spec": {
                                "components": [
                                    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                                ],
                                "process_params": {
                                    "temperature_c": 45,
                                    "water_content_ppm": 12,
                                },
                            }
                        },
                        "id": "call-formulation-similar",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_knowledge",
                        "args": {"query": "氟代碳酸乙烯酯 成膜添加剂", "top_k": 5},
                        "id": "call-formulation-knowledge",
                    }
                ],
            ),
            AIMessage(
                content=(
                    "已完成候选配方的规则校验与历史相似配方检索，并整理了可追溯的文献依据，"
                    "请审阅候选配方产物卡片并确认、编辑或拒绝。"
                )
            ),
        ]

    def material_turns(self) -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "list_templates",
                        "args": {},
                        "id": "call-material-templates",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "render_experiment_plan",
                        "args": {
                            "template_id": "electrolyte_preparation",
                            "params": {
                                "formulation_name": "高镍三元电解液候选配方 A",
                                "components": [
                                    {"name": "碳酸乙烯酯", "role": "solvent", "ratio": 0.30},
                                    {"name": "碳酸甲乙酯", "role": "solvent", "ratio": 0.45},
                                    {"name": "氟代碳酸乙烯酯", "role": "additive", "ratio": 0.05},
                                    {"name": "六氟磷酸锂", "role": "lithium_salt", "ratio": 0.20},
                                ],
                                "process_params": {
                                    "temperature_c": 45,
                                    "water_content_ppm": 12,
                                    "mixing_time_min": 30,
                                },
                                "batch_size_g": 100,
                                "evidence_refs": ["P-1"],
                            },
                        },
                        "id": "call-material-render",
                    }
                ],
            ),
            AIMessage(
                content=(
                    "已按实验模板生成实验方案，包含章节、步骤与物料清单，"
                    "请审阅实验方案产物卡片并确认、编辑或拒绝。"
                )
            ),
        ]

    def knowledge_turns(self) -> list[AIMessage]:
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_knowledge",
                        "args": {"query": "成膜添加剂", "top_k": 5},
                        "id": "call-knowledge-demo",
                    }
                ],
            ),
            AIMessage(content="已从知识库检索到相关文献依据，并整理了可追溯的原文位置。"),
        ]

    def review_turns(self) -> list[AIMessage]:
        smiles = [f"C{i}" for i in range(25)]
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "compute_properties",
                        "args": {"smiles": smiles, "properties": ["mw", "logp"]},
                        "id": "call-demo",
                    }
                ],
            ),
            AIMessage(content="批量物性计算已按您的确认完成，常规范围内的结果已整理。"),
        ]

    def delivery_turn(self, messages: list[Any], index: int, session_id: str) -> AIMessage:
        """Build the opt-in drill from real archived records and collaboration identities."""
        def output(name: str, occurrence: int = 0) -> dict[str, Any]:
            matches = [message for message in messages if getattr(message, "name", "") == name]
            if len(matches) <= occurrence:
                raise ValueError(f"delivery demo requires completed tool output: {name}")
            content = matches[occurrence].content
            payload = json.loads(content) if isinstance(content, str) else content
            if not isinstance(payload, dict) or not (
                payload.get("ok", False)
                or (name == "create_teammate" and isinstance(payload.get("teammate"), dict))
            ):
                raise ValueError(f"delivery demo tool failed: {name}")
            return payload

        thread_id = str(
            ((var_child_runnable_config.get() or {}).get("configurable") or {}).get("thread_id", "")
        )
        if thread_id.startswith("teammate:"):
            actor = f"teammate:{thread_id.removeprefix('teammate:')}"
            return DemoScript.delivery_teammate_turn(messages, index, actor, output)
        if index == 0:
            name, args, call_id = "activate_skill", {"skill_id": "molecule_screening"}, "activate"
        elif index == 1:
            name, args, call_id = (
                "search_compounds",
                {"query": "碳酸乙烯酯", "top_k": 5},
                "large-result",
            )
        elif index == 2:
            reference = next(
                (
                    str(message.additional_kwargs["raw_record_id"])
                    for message in messages
                    if message.type == "human" and message.additional_kwargs.get("raw_record_id")
                ),
                None,
            )
            if not session_id or reference is None:
                raise ValueError("delivery demo requires a persisted current-session raw record")
            name, args, call_id = (
                names.MEMORY_WRITE,
                {
                    "key": "goal/delivery-recovery",
                    "kind": "goal",
                    "value": "验证离线部署、协作记忆与完整原始档案恢复",
                    "refs": [reference],
                    "tags": ["issue-124", "offline-recovery"],
                    "pinned": True,
                },
                "goal-card",
            )
        elif index in (3, 4):
            suffix = "one" if index == 3 else "two"
            name, args, call_id = (
                "create_teammate",
                {
                    "name": f"delivery-recovery-{suffix}",
                    "task": f"验证第 {index - 2} 位协作者的 board 任务、消息与原始档案恢复",
                    "idempotency_key": f"issue-124:{session_id}:teammate-{suffix}",
                    "tools": [
                        "search_compounds",
                        "list_team_tasks",
                        "update_team_task",
                        "send_team_message",
                    ],
                },
                f"teammate-{suffix}",
            )
        elif index == 5:
            reference = next(
                (
                    str(message.additional_kwargs["raw_record_id"])
                    for message in messages
                    if message.type == "human" and message.additional_kwargs.get("raw_record_id")
                ),
                None,
            )
            if not session_id or reference is None:
                raise ValueError("delivery demo requires a persisted current-session raw record")
            name, args, call_id = (
                names.MEMORY_WRITE,
                {
                    "key": "note/issue-124-input",
                    "kind": "note",
                    "value": "离线部署、备份恢复和继续消费的公开验收请求",
                    "refs": [reference],
                    "tags": ["issue-124", "offline-recovery"],
                    "idempotency_key": f"issue-124:{session_id}:input",
                },
                "memory-index",
            )
        elif index in (6, 7):
            teammate = output("create_teammate", index - 6)["teammate"]
            name, args, call_id = (
                "get_teammate",
                {"teammate_id": teammate["id"]},
                f"actor-{index - 5}",
            )
        elif index in (8, 9):
            actor = output("get_teammate", index - 8)["teammate"]["actor_id"]
            name, args, call_id = (
                "create_team_task",
                {
                    "title": f"离线恢复 board 任务 {index - 7}",
                    "detail": "真实协作者任务、消息和关联原始记录必须在恢复后保持一致",
                    "assignee_actor_id": actor,
                    "idempotency_key": f"issue-124:{session_id}:board-{index - 7}",
                },
                f"board-{index - 7}",
            )
        elif index in (10, 11):
            board = output("create_team_task", index - 10)
            actor = output("get_teammate", index - 10)["teammate"]["actor_id"]
            board_task = board.get("task") or board.get("team_task")
            if not isinstance(board_task, dict):
                raise ValueError("delivery demo requires the created board task identity")
            name, args, call_id = (
                "send_team_message",
                {
                    "task_id": board_task["id"],
                    "recipient_actor_id": actor,
                    "content": f"请在恢复后继续处理 board 任务 {index - 9}，保留完整原始档案。",
                    "record_refs": board_task.get("record_refs", []),
                    "idempotency_key": f"issue-124:{session_id}:message-{index - 9}",
                },
                f"message-{index - 9}",
            )
        elif index == 12:
            name, args, call_id = (
                "compute_properties",
                {"smiles": ["CCO"], "properties": ["molecular_weight", "logp"]},
                "declaration",
            )
        elif index == 13:
            declarations = output("compute_properties").get("mcp_declarations") or []
            suggestion_id = next(
                (
                    item.get("suggestion_id")
                    for item in declarations
                    if item.get("type") == "memory.card.suggested" and item.get("suggestion_id")
                ),
                None,
            )
            if suggestion_id is None:
                raise ValueError("delivery demo requires a persisted memory suggestion identity")
            name, args, call_id = (
                names.MEMORY_INDEX_IGNORE,
                {"suggestion_id": suggestion_id},
                "declaration-decision",
            )
        elif index == 14:
            name, args, call_id = (
                "get_compound",
                {"compound_id": "issue-124-async-lease"},
                "async-lease",
            )
        else:
            last_human = next(
                (item for item in reversed(messages) if getattr(item, "type", "") == "human"),
                None,
            )
            human_text = (
                last_human.content
                if isinstance(getattr(last_human, "content", ""), str)
                else json.dumps(getattr(last_human, "content", ""), ensure_ascii=False)
            )
            if "团队任务状态更新：" in human_text:
                return AIMessage(
                    content="已记录协作者团队任务状态更新，结果与原始档案引用保持不变。"
                )
            return AIMessage(
                content="issue-124 离线部署、多协作者 board、协作记忆与原始档案验收数据已写入。"
            )
        return AIMessage(
            content="",
            tool_calls=[
                {"name": name, "args": args, "id": f"call-delivery-{session_id}-{call_id}"}
            ],
        )

    def delivery_teammate_turn(self, 
        messages: list[Any],
        index: int,
        actor: str,
        output: Callable[[str, int], dict[str, Any]],
    ) -> AIMessage:
        if index == 0:
            return AIMessage(content="等待主助手分配 board 任务；真实任务唤醒后再执行。")
        if index == 1:
            name, args, call_id = "list_team_tasks", {}, "board-list"
        elif index == 2:
            tasks = output("list_team_tasks").get("tasks") or []
            task = next(
                (
                    item
                    for item in tasks
                    if item.get("assignee_actor_id") == actor
                    and item.get("status") not in {"completed", "failed", "cancelled"}
                ),
                None,
            )
            if task is None:
                raise ValueError("delivery demo teammate has no assigned active board task")
            name, args, call_id = (
                "update_team_task",
                {
                    "task_id": task["id"],
                    "expected_version": task["version"],
                    "status": "completed",
                    "result": "协作者已核验 board 任务，恢复后继续消费保持幂等。",
                    "record_refs": task.get("record_refs", []),
                },
                "board-complete",
            )
        else:
            return AIMessage(content="协作者 board 任务已完成，原始档案与消息引用保持不变。")
        return AIMessage(
            content="",
            tool_calls=[{"name": name, "args": args, "id": f"call-delivery-{actor}-{call_id}"}],
        )

    def delivery_turns(self) -> list[AIMessage]:
        """Static fallback for callers which inspect demo scripts outside a run."""
        return [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "activate_skill",
                        "args": {"skill_id": "molecule_screening"},
                        "id": "call-delivery-activate",
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "碳酸乙烯酯", "top_k": 5},
                        "id": "call-delivery-large-result",
                    }
                ],
            ),
        ]


DemoScript = DemoScriptLibrary()
