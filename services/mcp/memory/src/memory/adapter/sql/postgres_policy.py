from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlglot import exp, parse
from sqlglot.errors import ParseError

from memory.application.hot_note.model import ActorIdentity


class SqlRejected(ValueError):
    pass


@dataclass(frozen=True)
class CompiledSelect:
    sql: str
    parameters: tuple[Any, ...]


class PostgresSelectPolicy:
    """Structural PostgreSQL SELECT allowlist and fixed-scope view rewriter."""

    _NODES = (
        exp.Select,
        exp.Column,
        exp.Identifier,
        exp.Table,
        exp.From,
        exp.Where,
        exp.Limit,
        exp.Literal,
        exp.EQ,
    )
    _COLUMNS = {
        "index_id",
        "version",
        "reason",
        "summary",
        "tags",
        "record_refs",
        "content_sha256",
        "actor_id",
        "created_at",
        "provenance",
    }

    def __init__(self, identity: ActorIdentity, session_id: UUID, *, row_limit: int) -> None:
        self.identity = identity
        self.session_id = session_id
        self._row_limit = row_limit

    def compile(self, sql: str) -> CompiledSelect:
        if sql.count(";") > (1 if sql.rstrip().endswith(";") else 0):
            raise SqlRejected("multiple SQL statements are not allowed")
        try:
            statements = parse(sql, read="postgres")
        except ParseError as exc:
            raise SqlRejected("invalid PostgreSQL SELECT") from exc
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            raise SqlRejected("exactly one SELECT statement is required")
        query = statements[0]
        self._validate(query)
        table = query.args["from_"].this
        table.set("this", exp.to_identifier("memory_index_scoped"))
        table.set("db", exp.to_identifier("mcp_memory"))
        self._bound_limit(query)
        return CompiledSelect(
            query.sql(dialect="postgres"),
            (),
        )

    def _validate(self, query: exp.Select) -> None:
        for key in (
            "with_",
            "into",
            "locks",
            "laterals",
            "joins",
            "qualify",
            "windows",
            "distinct",
            "kind",
            "group",
            "having",
            "order",
            "offset",
            "sample",
            "pivots",
        ):
            if query.args.get(key):
                raise SqlRejected(f"SELECT {key} is not allowed")
        source = query.args.get("from_")
        if source is None or not isinstance(source.this, exp.Table):
            raise SqlRejected("one memory_index view is required")
        table = source.this
        if table.name != "memory_index" or table.db or table.catalog:
            raise SqlRejected("only the unqualified memory_index view is allowed")
        for node in query.walk():
            if not isinstance(node, self._NODES):
                raise SqlRejected(f"SQL construct {type(node).__name__} is not allowed")
            if node.comments or node.args.get("_comments"):
                raise SqlRejected("SQL comments are not allowed")
            if isinstance(node, exp.Column) and (
                node.table
                or node.db
                or node.catalog
                or node.name not in self._COLUMNS | {"record_id"}
            ):
                raise SqlRejected("column is not exposed by memory_index")
            if isinstance(node, exp.Table) and node is not table:
                raise SqlRejected("additional tables are not allowed")
        for projection in query.expressions:
            if projection.is_star or projection.name not in self._COLUMNS:
                raise SqlRejected("only explicit metadata columns may be returned")

    def _require_bounded_lookup(self, query: exp.Select) -> None:
        where = query.args.get("where")
        predicate = where.this if where else None
        while isinstance(predicate, exp.Paren):
            predicate = predicate.this
        if not isinstance(predicate, exp.EQ) or not isinstance(predicate.this, exp.Column):
            raise SqlRejected("WHERE index_id = '<uuid>' or record_id = '<uuid>' is required")
        if predicate.this.name not in ("index_id", "record_id") or not isinstance(
            predicate.expression, exp.Literal
        ):
            raise SqlRejected("record lookup must use a literal UUID")
        try:
            from uuid import UUID

            UUID(predicate.expression.this)
        except ValueError as exc:
            raise SqlRejected("record lookup must be a UUID") from exc

    def _bound_limit(self, query: exp.Select) -> None:
        self._require_bounded_lookup(query)
        limit = query.args.get("limit")
        if limit is None:
            query.set("limit", exp.Limit(expression=exp.Literal.number(self._row_limit)))
            return
        value = limit.expression
        if not isinstance(value, exp.Literal) or value.is_string or not value.this.isdigit():
            raise SqlRejected("LIMIT must be a non-negative integer literal")
        if int(value.this) < 1:
            raise SqlRejected("LIMIT must be positive")
        limit.set("expression", exp.Literal.number(min(int(value.this), self._row_limit)))
