from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sextans.common import Uuid7
from sextans.contracts import (
    SCHEMA_VERSION,
    ArtifactCard,
    ArtifactType,
    MCPErrorCode,
    MCPErrorEnvelope,
    ValidationReport,
    ValidationScope,
)

ToolFn = Callable[[dict[str, Any]], Any]

PROPERTY_ALIASES = {"mw": "molecular_weight", "homo": "homo_ev", "lumo": "lumo_ev"}
ROLE_LABELS = {
    "solvent": "溶剂",
    "co_solvent": "共溶剂",
    "additive": "添加剂",
    "lithium_salt": "锂盐",
}


class ReplayFixtureReader:
    """Loads the JSON fixtures shared by the offline MCP replay tools."""

    def load(self, path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8"))


ReplayFixtureLoader = ReplayFixtureReader()


class ReplayKnowledgeBase:
    """Deterministic in-memory knowledge base backed by the replay corpus fixture."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._corpora = list(data.get("corpora", []))
        self._passages = list(data.get("passages", []))

    @classmethod
    def from_file(cls, path: Path) -> ReplayKnowledgeBase:
        return cls(ReplayFixtureLoader.load(path))

    def list_corpora(self, args: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "corpora": self._corpora,
            "total": len(self._corpora),
            "summary": f"共 {len(self._corpora)} 个可用语料库",
        }

    def search_knowledge(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        if not query:
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "query 不能为空")
        corpus_ids = args.get("corpus_ids")
        source_types = args.get("source_types")
        top_k = int(args.get("top_k") or 8)
        lowered = query.lower()
        scored: list[tuple[float, dict[str, Any]]] = []
        for passage in self._passages:
            if corpus_ids and passage["corpus_id"] not in corpus_ids:
                continue
            if source_types and passage["source_type"] not in source_types:
                continue
            hits = sum(1 for keyword in passage["keywords"] if keyword.lower() in lowered)
            if hits == 0:
                continue
            score = round(min(0.99, 0.5 + 0.05 * hits + 0.1 * float(passage["score"])), 4)
            scored.append((score, passage))
        scored.sort(key=lambda item: item[0], reverse=True)
        passages = []
        for score, passage in scored[:top_k]:
            passages.append(
                {
                    "passage_id": passage["passage_id"],
                    "corpus_id": passage["corpus_id"],
                    "source_type": passage["source_type"],
                    "title": passage["title"],
                    "authors_or_assignee": passage.get("authors_or_assignee"),
                    "year": passage.get("year"),
                    "identifier": passage.get("identifier"),
                    "locator": passage.get("locator", {}),
                    "excerpt": passage["excerpt"],
                    "score": score,
                    "url": passage.get("url"),
                }
            )
        summary = (
            f"检索到 {len(passages)} 条文献依据"
            if passages
            else "未检索到相关文献片段，建议调整关键词或语料范围"
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "query": query,
            "passages": passages,
            "total": len(passages),
            "fallback": None,
            "low_confidence": not passages,
            "summary": summary,
        }

    def fetch_passage(self, args: dict[str, Any]) -> dict[str, Any]:
        passage_id = str(args.get("passage_id") or "").strip()
        if not passage_id:
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "passage_id 不能为空")
        for passage in self._passages:
            if passage["passage_id"] == passage_id:
                return {
                    "schema_version": SCHEMA_VERSION,
                    "ok": True,
                    "passage": {
                        "passage_id": passage["passage_id"],
                        "document_id": f"DOC-{passage['passage_id']}",
                        "corpus_id": passage["corpus_id"],
                        "source_type": passage["source_type"],
                        "title": passage["title"],
                        "authors_or_assignee": passage.get("authors_or_assignee"),
                        "year": passage.get("year"),
                        "identifier": passage.get("identifier"),
                        "locator": passage.get("locator", {}),
                        "content": passage["content"],
                        "excerpt": passage["excerpt"],
                        "url": passage.get("url"),
                        "metadata": {},
                    },
                    "summary": f"已读取片段 {passage_id}",
                }
        return MCPErrorEnvelope.failure(
            MCPErrorCode.NOT_FOUND, "未找到该文献片段", details={"passage_id": passage_id}
        )



class ReplayCompoundLibrary:
    """Deterministic compound library and property calculator backed by replay fixtures."""

    def __init__(self, compounds: list[dict[str, Any]]) -> None:
        self._compounds = compounds

    @classmethod
    def from_file(cls, path: Path) -> ReplayCompoundLibrary:
        return cls(ReplayFixtureLoader.load(path))

    def search_compounds(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        if not query:
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "query 不能为空")
        top_k = int(args.get("top_k") or 10)
        lowered = query.lower()
        matches = [item for item in self._compounds if self._matches(item, lowered)]
        matches = matches[:top_k]
        items = [self._record(item) for item in matches]
        summary = f"检索到 {len(items)} 个化合物" if items else "未检索到匹配的化合物"
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "query": query,
            "items": items,
            "total": len(items),
            "summary": summary,
        }

    def get_compound(self, args: dict[str, Any]) -> dict[str, Any]:
        compound_id = str(args.get("compound_id") or "").strip()
        if not compound_id:
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "compound_id 不能为空")
        for item in self._compounds:
            if item["compound_id"] == compound_id:
                return {
                    "schema_version": SCHEMA_VERSION,
                    "ok": True,
                    "compound": self._record(item),
                    "summary": f"已读取化合物 {item['name']}",
                }
        return MCPErrorEnvelope.failure(
            MCPErrorCode.NOT_FOUND, "未找到该化合物", details={"compound_id": compound_id}
        )

    def compute_properties(self, args: dict[str, Any]) -> dict[str, Any]:
        smiles_list = args.get("smiles")
        properties = args.get("properties")
        if not isinstance(smiles_list, list) or not smiles_list:
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "smiles 不能为空")
        if not isinstance(properties, list) or not properties:
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "properties 不能为空")
        requested = [PROPERTY_ALIASES.get(str(name), str(name)) for name in properties]
        results: list[dict[str, Any]] = []
        valid_count = 0
        for smiles in smiles_list:
            compound = self._by_smiles(str(smiles))
            if compound is None:
                results.append(
                    {
                        "smiles": smiles,
                        "valid": False,
                        "molecular_formula": None,
                        "molecular_weight": None,
                        "properties": {},
                        "error": "无法解析分子结构",
                    }
                )
                continue
            valid_count += 1
            values = {name: compound["properties"].get(name) for name in requested}
            values = {name: value for name, value in values.items() if value is not None}
            if "molecular_weight" in requested:
                values["molecular_weight"] = compound["molecular_weight"]
            results.append(
                {
                    "smiles": smiles,
                    "valid": True,
                    "molecular_formula": compound["molecular_formula"],
                    "molecular_weight": compound["molecular_weight"],
                    "properties": values,
                    "error": None,
                }
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "results": results,
            "valid_count": valid_count,
            "invalid_count": len(results) - valid_count,
            "summary": f"已完成 {valid_count} 个分子的物性计算",
        }

    def rank_candidates(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._rank(args, publish=False)

    def publish_ranked_candidates(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._rank(args, publish=True)

    def _rank(self, args: dict[str, Any], *, publish: bool) -> dict[str, Any]:
        candidates = args.get("candidates")
        criteria = args.get("criteria")
        if not isinstance(candidates, list) or not candidates:
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "candidates 不能为空")
        if not isinstance(criteria, dict) or not isinstance(criteria.get("weights"), dict):
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "criteria.weights 不能为空")
        weights = {
            PROPERTY_ALIASES.get(str(key), str(key)): float(value)
            for key, value in criteria["weights"].items()
        }
        ranges = criteria.get("ranges") or {}
        top_k = int(criteria.get("top_k") or 10)
        scored: list[dict[str, Any]] = []
        excluded: list[dict[str, Any]] = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            molecule_id = str(candidate.get("molecule_id") or "")
            compound = self._by_id(molecule_id) or self._by_smiles(
                str(candidate.get("smiles") or "")
            )
            properties = dict(candidate.get("properties") or {})
            if compound is not None:
                for key, value in compound["properties"].items():
                    properties.setdefault(key, value)
                properties.setdefault("molecular_weight", compound["molecular_weight"])
            failed_range = self._range_violation(properties, ranges)
            if failed_range is not None:
                excluded.append({"molecule_id": molecule_id, "reason": failed_range})
                continue
            score = sum(
                weight * float(properties.get(name, 0.0)) for name, weight in weights.items()
            )
            scored.append(
                {
                    "molecule_id": molecule_id,
                    "name": candidate.get("name") or (compound or {}).get("name"),
                    "smiles": candidate.get("smiles") or (compound or {}).get("smiles"),
                    "properties": properties,
                    "score": round(score, 4),
                    "rationale": "按加权性质得分排序：" + "、".join(weights),
                }
            )
        scored.sort(key=lambda item: item["score"], reverse=True)
        ranked = []
        for index, item in enumerate(scored[:top_k], start=1):
            ranked.append({"rank": index, **item})
        summary = (
            f"已按 {len(ranked)} 个候选分子排序"
            + (f"，排除 {len(excluded)} 个" if excluded else "")
            if ranked
            else "没有满足条件的候选分子"
        )
        proposal = {"candidates": candidates, "criteria": criteria}
        report = ValidationReport(
            validation_id=str(Uuid7.new()),
            domain="molecule_candidates",
            status="passed" if ranked else "failed",
            scope=ValidationScope(
                domain="离线分子候选排序重放",
                covered=["重放物性值", "已编码范围与加权排序"],
                limitations=["仅重放固定夹具，不证明可合成、绝对安全或实验成功"],
                required_inputs=["candidates", "criteria.weights"],
            ),
            input=proposal,
            input_hash=ValidationReport.canonical_hash(proposal),
            rule_set_version="replay-molecule-rules-v1",
            implementation_version="replay-property-fixtures-v1",
            violations=[
                {
                    "code": "hard_constraint_failed",
                    "kind": "violation",
                    "message": item["reason"],
                    "input_ref": f"candidates[{index}]",
                }
                for index, item in enumerate(excluded)
            ],
        )
        artifact_card = None
        if publish:
            if ranked:
                payload = {
                    "candidates": [
                        {
                            "molecule_id": item["molecule_id"],
                            "name": item["name"],
                            "smiles": item["smiles"],
                            "properties": item["properties"],
                            "rank": item["rank"],
                            "score": item["score"],
                            "rationale": item["rationale"],
                        }
                        for item in ranked
                    ],
                    "excluded": excluded,
                    "criteria": criteria,
                }
                artifact_id = Uuid7.new()
                report = report.bind_artifact(artifact_id, payload)
                artifact_card = ArtifactCard(
                    artifact_type=ArtifactType.MOLECULE_CANDIDATES,
                    artifact_id=artifact_id,
                    title=f"候选分子（{len(ranked)} 个）",
                    summary=summary,
                    payload=payload,
                    validation=report,
                    validation_state="verified",
                ).model_dump(mode="json")
            else:
                artifact_card = ArtifactCard(
                    artifact_type=ArtifactType.MOLECULE_CANDIDATES,
                    title="探索记录：未通过",
                    summary="仅供修正，不是已核验候选",
                    payload=proposal,
                    validation=report,
                    validation_state="failed",
                ).model_dump(mode="json")
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "operation_id": args.get("operation_id"),
            "ranked": ranked,
            "excluded": excluded,
            "criteria": criteria,
            "validation": report.model_dump(mode="json"),
            "artifact_card": artifact_card,
            "summary": summary,
        }

    def _matches(self, item: dict[str, Any], lowered: str) -> bool:
        haystack = [
            item["name"],
            item.get("cas_number") or "",
            item.get("smiles") or "",
            item.get("molecular_formula") or "",
            *item.get("tags", []),
        ]
        return any(
            lowered in field.lower() or field.lower() in lowered for field in haystack if field
        )

    def _record(self, item: dict[str, Any]) -> dict[str, Any]:
        return {
            "compound_id": item["compound_id"],
            "name": item["name"],
            "cas_number": item.get("cas_number"),
            "smiles": item.get("smiles"),
            "molecular_formula": item.get("molecular_formula"),
            "molecular_weight": item.get("molecular_weight"),
            "properties": item.get("properties", {}),
            "source": item.get("source"),
        }

    def _by_id(self, compound_id: str) -> dict[str, Any] | None:
        return next((item for item in self._compounds if item["compound_id"] == compound_id), None)

    def _by_smiles(self, smiles: str) -> dict[str, Any] | None:
        return next((item for item in self._compounds if item.get("smiles") == smiles), None)

    @staticmethod
    def _range_violation(properties: dict[str, Any], ranges: dict[str, Any]) -> str | None:
        for name, bounds in ranges.items():
            key = PROPERTY_ALIASES.get(str(name), str(name))
            value = properties.get(key)
            if value is None or not isinstance(bounds, dict):
                continue
            minimum = bounds.get("min")
            maximum = bounds.get("max")
            if minimum is not None and value < minimum:
                return f"{key} 低于下限 {minimum}"
            if maximum is not None and value > maximum:
                return f"{key} 高于上限 {maximum}"
        return None



class ReplayFormulationRules:
    """Deterministic formulation rule checker and similarity search over replay fixtures."""

    def __init__(self, formulations: list[dict[str, Any]]) -> None:
        self._formulations = formulations

    @classmethod
    def from_file(cls, path: Path) -> ReplayFormulationRules:
        return cls(ReplayFixtureLoader.load(path))

    def validate_formulation(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._validate(args, publish=False)

    def validate_and_publish_formulation(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._validate(args, publish=True)

    def _validate(self, args: dict[str, Any], *, publish: bool) -> dict[str, Any]:
        components = args.get("components")
        if not isinstance(components, list) or not components:
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "components 不能为空")
        process_params = args.get("process_params") or {}
        name = str(args.get("name") or "候选配方")
        findings = self._findings(components, process_params)
        errors = sum(1 for item in findings if item["severity"] == "error" and not item["passed"])
        warnings = sum(
            1 for item in findings if item["severity"] == "warning" and not item["passed"]
        )
        report = {
            "passed": errors == 0,
            "rules_checked": len(findings),
            "errors": errors,
            "warnings": warnings,
            "findings": findings,
        }
        proposal = {"components": components, "process_params": process_params, "name": name}
        violations = [
            {
                "code": "hard_constraint_failed",
                "kind": "violation",
                "message": item["message"],
                "input_ref": "components" if item["category"] != "safety" else "process_params",
                "rule_key": item["rule_key"],
            }
            for item in findings
            if not item["passed"] and item["severity"] == "error"
        ]
        status = "failed" if violations else ("passed_with_warnings" if warnings else "passed")
        validation = ValidationReport(
            validation_id=str(Uuid7.new()),
            domain="formulation_candidates",
            status=status,
            scope=ValidationScope(
                domain="离线配方规则重放",
                covered=[item["rule_key"] for item in findings],
                limitations=["仅通过当前编码规则，不证明可合成、绝对安全或实验成功"],
                required_inputs=["components.name", "components.ratio"],
            ),
            input=proposal,
            input_hash=ValidationReport.canonical_hash(proposal),
            rule_set_version="replay-formulation-rules-v1",
            implementation_version="replay-formulation-evaluator-v1",
            findings=findings,
            violations=violations,
            warnings=[
                {
                    "code": "advisory_rule_failed",
                    "kind": "warning",
                    "message": item["message"],
                    "input_ref": "components",
                    "rule_key": item["rule_key"],
                }
                for item in findings
                if not item["passed"] and item["severity"] == "warning"
            ],
        )
        artifact_card = None
        if publish:
            if report["passed"]:
                payload = {
                    "candidates": [
                        {
                            "name": name,
                            "components": components,
                            "process_params": process_params,
                            "validation_report": report,
                            "rationale": "通过全部硬约束校验",
                        }
                    ]
                }
                artifact_id = Uuid7.new()
                validation = validation.bind_artifact(artifact_id, payload)
                artifact_card = ArtifactCard(
                    artifact_type=ArtifactType.FORMULATION_CANDIDATES,
                    artifact_id=artifact_id,
                    title=f"候选配方：{name}",
                    summary=f"规则校验通过（{len(findings)} 条规则，{warnings} 条提示）",
                    payload=payload,
                    validation=validation,
                    validation_state="verified",
                ).model_dump(mode="json")
            else:
                artifact_card = ArtifactCard(
                    artifact_type=ArtifactType.FORMULATION_CANDIDATES,
                    title="探索记录：未通过",
                    summary="仅供修正，不是已核验候选",
                    payload=proposal,
                    validation=validation,
                    validation_state="failed",
                ).model_dump(mode="json")
        summary = (
            f"配方规则校验通过，共检查 {len(findings)} 条规则"
            if report["passed"]
            else f"配方未通过 {errors} 条硬约束"
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "operation_id": args.get("operation_id"),
            "passed": report["passed"],
            "report": report,
            "validation": validation.model_dump(mode="json"),
            "artifact_card": artifact_card,
            "summary": summary,
        }

    def find_similar_formulations(self, args: dict[str, Any]) -> dict[str, Any]:
        spec = args.get("spec")
        if not isinstance(spec, dict):
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "spec 必须为对象")
        components = spec.get("components") or []
        process_params = spec.get("process_params") or {}
        if not components and not process_params:
            return MCPErrorEnvelope.failure(
                MCPErrorCode.INVALID_INPUT, "spec 至少需要包含 components 或 process_params"
            )
        names = {str(item.get("name")) for item in components if isinstance(item, dict)}
        scored: list[tuple[float, dict[str, Any], str]] = []
        for formulation in self._formulations:
            other_names = {str(item.get("name")) for item in formulation["components"]}
            union = names | other_names
            overlap = len(names & other_names) / len(union) if union else 0.0
            other_params = formulation.get("spec", {}).get("process_params", {})
            score = 0.7 * overlap
            reasons = [f"组分重合 {len(names & other_names)}/{len(union)}"]
            temperature = process_params.get("temperature_c")
            other_temperature = other_params.get("temperature_c")
            if (
                isinstance(temperature, (int, float))
                and isinstance(other_temperature, (int, float))
                and abs(temperature - other_temperature) <= 10
            ):
                score += 0.15
                reasons.append("工艺温度接近")
            water = process_params.get("water_content_ppm")
            other_water = other_params.get("water_content_ppm")
            if (
                isinstance(water, (int, float))
                and isinstance(other_water, (int, float))
                and abs(water - other_water) <= 5
            ):
                score += 0.15
                reasons.append("水分控制接近")
            scored.append((round(min(1.0, score), 4), formulation, "；".join(reasons)))
        scored.sort(key=lambda item: item[0], reverse=True)
        items = [
            {
                "formulation_id": formulation["formulation_id"],
                "name": formulation["name"],
                "components": formulation["components"],
                "process_params": formulation.get("spec", {}).get("process_params", {}),
                "source": formulation.get("source"),
                "similarity": similarity,
                "match_reason": reason,
            }
            for similarity, formulation, reason in scored[:3]
        ]
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "spec": spec,
            "items": items,
            "total": len(items),
            "summary": f"找到 {len(items)} 个相似历史配方",
        }

    def _findings(
        self, components: list[dict[str, Any]], process_params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        ratios = [float(item.get("ratio") or 0) for item in components]
        ratio_sum = sum(ratios)
        names = [str(item.get("name") or "") for item in components]
        roles = [str(item.get("role") or "") for item in components]
        pc_ratios = [
            float(item.get("ratio") or 0)
            for item in components
            if "碳酸丙烯酯" in str(item.get("name"))
        ]
        additive_total = sum(
            float(item.get("ratio") or 0) for item in components if item.get("role") == "additive"
        )
        solvent_total = sum(
            float(item.get("ratio") or 0)
            for item in components
            if item.get("role") in ("solvent", "co_solvent")
        )
        litfsi_ratios = [
            float(item.get("ratio") or 0)
            for item in components
            if "LiTFSI" in str(item.get("name"))
        ]
        water = process_params.get("water_content_ppm")
        flash = process_params.get("flash_point_c")
        has_fec = any("氟代碳酸乙烯酯" in name for name in names)
        has_pc = any("碳酸丙烯酯" in name for name in names)
        forbidden = any(
            any(token in name for token in ("PFOA", "全氟辛酸", "石棉")) for name in names
        )
        has_salt = any(role == "lithium_salt" for role in roles)
        return [
            self._finding(
                "ratio.sum",
                "配方各组分配比之和应为 1（允许 ±0.02 误差）",
                "ratio",
                "error",
                0.98 <= ratio_sum <= 1.02,
                f"配比之和为 {ratio_sum:.3f}",
            ),
            self._finding(
                "compatibility.pc_limit",
                "碳酸丙烯酯（PC）配比不超过 0.20，避免石墨负极共嵌入",
                "compatibility",
                "error",
                all(value <= 0.20 for value in pc_ratios),
                "碳酸丙烯酯配比符合上限"
                if all(value <= 0.20 for value in pc_ratios)
                else "碳酸丙烯酯配比超过 0.20",
            ),
            self._finding(
                "compatibility.fec_pc_pair",
                "同时使用氟代碳酸乙烯酯（FEC）与碳酸丙烯酯（PC）时需关注成膜均匀性",
                "compatibility",
                "warning",
                not (has_fec and has_pc),
                "未同时使用 FEC 与 PC"
                if not (has_fec and has_pc)
                else "同时使用 FEC 与 PC，需关注成膜均匀性",
            ),
            self._finding(
                "safety.water_content_max",
                "电解液水分含量不超过 20 ppm",
                "safety",
                "error",
                isinstance(water, (int, float)) and 0 <= water <= 20,
                f"水分含量 {water} ppm",
            ),
            self._finding(
                "safety.additive_limit",
                "功能添加剂总配比不超过 0.10",
                "safety",
                "error",
                additive_total <= 0.10,
                f"添加剂总配比 {additive_total:.3f}",
            ),
            self._finding(
                "safety.flash_point_min",
                "体系闪点不低于 25 ℃",
                "safety",
                "warning",
                flash is None or float(flash) >= 25,
                f"闪点 {flash} ℃" if flash is not None else "未提供闪点",
            ),
            self._finding(
                "cost.expensive_salt_limit",
                "高成本锂盐（LiTFSI）配比不超过 0.05",
                "cost",
                "warning",
                all(value <= 0.05 for value in litfsi_ratios),
                "LiTFSI 配比符合上限"
                if all(value <= 0.05 for value in litfsi_ratios)
                else "LiTFSI 配比超过 0.05",
            ),
            self._finding(
                "cost.solvent_ratio_min",
                "溶剂总配比不低于 0.60",
                "cost",
                "warning",
                solvent_total >= 0.60,
                f"溶剂总配比 {solvent_total:.3f}",
            ),
            self._finding(
                "regulatory.forbidden_substance",
                "不得使用法规禁用物质（全氟辛酸 PFOA、石棉等）",
                "regulatory",
                "error",
                not forbidden,
                "未发现禁用物质" if not forbidden else "发现法规禁用物质",
            ),
            self._finding(
                "regulatory.lithium_salt_required",
                "配方必须包含至少一种锂盐",
                "regulatory",
                "error",
                has_salt,
                "包含锂盐" if has_salt else "缺少锂盐",
            ),
        ]

    @staticmethod
    def _finding(
        rule_key: str,
        description: str,
        category: str,
        severity: str,
        passed: bool,
        message: str,
    ) -> dict[str, Any]:
        return {
            "rule_key": rule_key,
            "description": description,
            "category": category,
            "severity": severity,
            "passed": passed,
            "message": message,
        }



class ReplayTemplateLibrary:
    """Deterministic experiment template renderer backed by replay fixtures."""

    def __init__(self, templates: list[dict[str, Any]]) -> None:
        self._templates = templates

    @classmethod
    def from_file(cls, path: Path) -> ReplayTemplateLibrary:
        return cls(ReplayFixtureLoader.load(path))

    def list_templates(self, args: dict[str, Any]) -> dict[str, Any]:
        items = [
            {
                "template_id": template["template_id"],
                "name": template["name"],
                "description": template["description"],
                "version": template["version"],
                "parameters": template["parameters"],
            }
            for template in self._templates
        ]
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "items": items,
            "total": len(items),
            "summary": f"共 {len(items)} 个可用实验模板",
        }

    def render_experiment_plan(self, args: dict[str, Any]) -> dict[str, Any]:
        template_ref = str(args.get("template_id") or "").strip()
        params = args.get("params")
        if not template_ref:
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "template_id 不能为空")
        if not isinstance(params, dict):
            return MCPErrorEnvelope.failure(MCPErrorCode.INVALID_INPUT, "params 必须为对象")
        template = self._resolve(template_ref)
        if template is None:
            return MCPErrorEnvelope.failure(
                MCPErrorCode.NOT_FOUND,
                "未找到该实验模板",
                details={"template_id": template_ref},
            )
        formulation_name = params.get("formulation_name")
        if not isinstance(formulation_name, str) or not formulation_name.strip():
            return MCPErrorEnvelope.failure(
                MCPErrorCode.INVALID_INPUT, "缺少必填参数 formulation_name"
            )
        defaults = {
            parameter["name"]: parameter.get("default") for parameter in template["parameters"]
        }
        merged = {**defaults, **params}
        components = merged.get("components") or []
        process_params = merged.get("process_params") or {}
        batch_size = float(merged.get("batch_size_g") or 100)
        values = {
            "formulation_name": formulation_name,
            "batch_size_g": batch_size,
            "objective": merged.get("objective") or "",
            "temperature_c": process_params.get("temperature_c", 45),
            "mixing_time_min": process_params.get("mixing_time_min", 30),
            "mixing_speed_rpm": process_params.get("mixing_speed_rpm", 800),
            "target_water_ppm": merged.get("target_water_ppm", 20),
        }
        summary_text = "、".join(
            f"{item.get('name')} {float(item.get('ratio') or 0) * 100:.1f}%"
            for item in components
            if isinstance(item, dict)
        )
        process_text = "，".join(f"{key}={value}" for key, value in process_params.items())
        sections = []
        for title in template["sections"]:
            if title == "实验目的":
                content = str(values["objective"])
            elif title == "配方组成":
                content = f"配方名称：{formulation_name}\n{summary_text}"
            elif title == "工艺参数":
                content = process_text or "按模板默认工艺参数执行"
            elif title == "安全注意事项":
                content = (
                    "配制过程应在通风橱中进行，佩戴防护手套与护目镜；"
                    "锂盐与有机溶剂远离火源，废液分类收集。"
                )
            elif title == "质量检验":
                content = (
                    f"成品水分应不高于 {values['target_water_ppm']} ppm，"
                    "外观澄清无悬浮物，并记录电导率与密度。"
                )
            else:
                content = ""
            sections.append({"title": title, "content": content})
        steps = [
            {
                "order": step["order"],
                "title": step["title"],
                "description": self._render_text(step["description"], values),
                "duration_min": step.get("duration_min"),
            }
            for step in template["steps"]
        ]
        bom = []
        for item in components:
            if not isinstance(item, dict):
                continue
            ratio = item.get("ratio")
            amount = (
                round(float(ratio) * batch_size, 2) if isinstance(ratio, (int, float)) else None
            )
            bom.append(
                {
                    "name": str(item.get("name") or ""),
                    "role": ROLE_LABELS.get(
                        str(item.get("role") or ""), str(item.get("role") or "")
                    ),
                    "ratio": ratio if isinstance(ratio, (int, float)) else None,
                    "amount": amount,
                    "unit": "g",
                    "note": "",
                }
            )
        payload = {
            "template_id": template["template_id"],
            "template_name": template["name"],
            "template_version": template["version"],
            "title": f"{template['name']}：{formulation_name}",
            "objective": str(values["objective"]),
            "sections": sections,
            "steps": steps,
            "bill_of_materials": bom,
            "params": params,
            "evidence_refs": list(params.get("evidence_refs") or []),
        }
        summary = (
            f"{template['name']}（v{template['version']}），含 {len(sections)} 个章节、"
            f"{len(steps)} 个步骤、{len(bom)} 项物料"
        )
        artifact_card = ArtifactCard(
            artifact_type=ArtifactType.EXPERIMENT_PLAN,
            title=payload["title"],
            summary=summary,
            payload=payload,
        ).model_dump(mode="json")
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "template_id": template["template_id"],
            "template_name": template["name"],
            "template_version": template["version"],
            "artifact_card": artifact_card,
            "summary": summary,
        }

    def _resolve(self, template_ref: str) -> dict[str, Any] | None:
        if "@" in template_ref:
            name, version = template_ref.split("@", 1)
            return next(
                (
                    item
                    for item in self._templates
                    if item["template_id"] == name and str(item["version"]) == version
                ),
                None,
            )
        matches = [item for item in self._templates if item["template_id"] == template_ref]
        if not matches:
            return None
        return max(matches, key=lambda item: item["version"])

    @staticmethod
    def _render_text(text: str, values: dict[str, Any]) -> str:
        rendered = text
        for key, value in values.items():
            rendered = rendered.replace("{{ " + key + " }}", str(value))
        return rendered



class ReplayToolSet:
    """In-memory MCP tool replay so evaluation runs offline without MCP servers."""

    def __init__(self, data_dir: Path) -> None:
        self._knowledge = ReplayKnowledgeBase.from_file(data_dir / "knowledge_corpus.json")
        self._compounds = ReplayCompoundLibrary.from_file(data_dir / "compounds.json")
        self._formulations = ReplayFormulationRules.from_file(data_dir / "formulations.json")
        self._templates = ReplayTemplateLibrary.from_file(data_dir / "templates.json")

    @classmethod
    def default(cls) -> ReplayToolSet:
        return cls(Path(__file__).resolve().parents[6] / "evals" / "replay")

    def tools(self) -> dict[str, ToolFn]:
        return {
            "list_corpora": self._knowledge.list_corpora,
            "search_knowledge": self._knowledge.search_knowledge,
            "fetch_passage": self._knowledge.fetch_passage,
            "search_compounds": self._compounds.search_compounds,
            "get_compound": self._compounds.get_compound,
            "compute_properties": self._compounds.compute_properties,
            "rank_candidates": self._compounds.rank_candidates,
            "publish_ranked_candidates": self._compounds.publish_ranked_candidates,
            "validate_formulation": self._formulations.validate_formulation,
            "validate_and_publish_formulation": self._formulations.validate_and_publish_formulation,
            "find_similar_formulations": self._formulations.find_similar_formulations,
            "list_templates": self._templates.list_templates,
            "render_experiment_plan": self._templates.render_experiment_plan,
        }
