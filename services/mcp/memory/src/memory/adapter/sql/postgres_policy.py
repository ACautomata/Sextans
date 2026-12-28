from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlglot import exp, parse
from sqlglot.errors import ParseError

from memory.application.hotnote.model import ActorIdentity


class SqlRejected(ValueError):
    pass


@dataclass(frozen=True)
class CompiledSelect:
    sql: str
    parameters: tuple[Any, ...]


@dataclass(frozen=True)
class SelectPolicySpec:
    """Allowlisted table, columns and literal types for one scoped SELECT policy."""

    table_name: str
    view_schema: str
    view_name: str
    columns: tuple[str, ...]
    predicate_columns: frozenset[str]
    order_columns: frozenset[str]
    text_columns: frozenset[str]
    uuid_columns: frozenset[str]
    time_columns: frozenset[str]
    integer_columns: frozenset[str]
    json_columns: frozenset[str] = frozenset()
    json_key_column: str | None = None


class ScopedSelectCompiler:
    """Structural PostgreSQL SELECT allowlist compiler shared by scoped views."""

    _QUERY_KEYS = frozenset(
        {
            "kind",
            "hint",
            "distinct",
            "expressions",
            "limit",
            "operation_modifiers",
            "from_",
            "where",
            "order",
        }
    )
    _REJECTED_QUERY_VALUES = (
        "kind",
        "hint",
        "distinct",
        "operation_modifiers",
    )
    _COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
    _MAX_IN_LITERALS = 50
    _MAX_LITERAL_CHARS = 4096
    _MAX_JSON_CHARS = 8192

    def __init__(self, spec: SelectPolicySpec, row_limit: int) -> None:
        self._spec = spec
        self._row_limit = row_limit

    def compile(self, sql: str) -> CompiledSelect:
        if "\x00" in sql:
            raise SqlRejected("NUL bytes are not allowed")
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
        table.set("this", exp.to_identifier(self._spec.view_name))
        table.set("db", exp.to_identifier(self._spec.view_schema))
        self._bound_limit(query)
        return CompiledSelect(
            query.sql(dialect="postgres"),
            (),
        )

    def _validate(self, query: exp.Select) -> None:
        for key, value in query.args.items():
            if value is None:
                continue
            if key not in self._QUERY_KEYS:
                raise SqlRejected(f"SELECT {key} is not allowed")
        for key in self._REJECTED_QUERY_VALUES:
            if query.args.get(key):
                raise SqlRejected(f"SELECT {key} is not allowed")
        self._reject_comments(query)
        source = query.args.get("from_")
        if not isinstance(source, exp.From) or not isinstance(source.this, exp.Table):
            raise SqlRejected(f"one {self._spec.table_name} view is required")
        table = source.this
        if (
            table.name != self._spec.table_name
            or table.db
            or table.catalog
            or table.alias
        ):
            raise SqlRejected(
                f"only the unqualified {self._spec.table_name} view is allowed"
            )
        if not query.expressions:
            raise SqlRejected("an explicit projection is required")
        for projection in query.expressions:
            if not isinstance(projection, exp.Column):
                raise SqlRejected("only explicit metadata columns may be returned")
            self._validate_column(projection, self._spec.columns)
        where = query.args.get("where")
        if where is not None:
            if not isinstance(where, exp.Where):
                raise SqlRejected("invalid WHERE clause")
            self._validate_predicate(where.this, budget=[self._MAX_IN_LITERALS])
        order = query.args.get("order")
        if order is not None:
            self._validate_order(order)

    def _reject_comments(self, query: exp.Select) -> None:
        for node in query.walk():
            if node.comments or node.args.get("_comments"):
                raise SqlRejected("SQL comments are not allowed")

    def _validate_column(
        self, column: exp.Column, allowed: frozenset[str] | tuple[str, ...]
    ) -> str:
        if not isinstance(column, exp.Column):
            raise SqlRejected("only exposed columns may be referenced")
        if column.table or column.db or column.catalog:
            raise SqlRejected("qualified columns are not allowed")
        name = column.name
        if name not in allowed:
            raise SqlRejected(
                f"column {name!r} is not exposed by {self._spec.table_name}"
            )
        return name

    def _predicate_column(self, node: exp.Expression) -> str:
        return self._validate_column(node, self._spec.predicate_columns)

    def _literal(
        self, node: exp.Expression, *, casts: frozenset[str] = frozenset()
    ) -> exp.Literal:
        if isinstance(node, exp.Cast):
            target = node.args.get("to")
            if (
                not isinstance(target, exp.DataType)
                or not isinstance(target.this, exp.DataType.Type)
                or target.this.name not in casts
                or not isinstance(node.this, exp.Literal)
            ):
                raise SqlRejected("only validated literal casts are allowed")
            node = node.this
        if not isinstance(node, exp.Literal):
            raise SqlRejected("comparisons require literal values")
        return node

    def _string(
        self, node: exp.Expression, *, casts: frozenset[str] = frozenset()
    ) -> str:
        literal = self._literal(node, casts=casts)
        if not literal.is_string:
            raise SqlRejected("a string literal is required")
        value = str(literal.this)
        if not value or len(value) > self._MAX_LITERAL_CHARS:
            raise SqlRejected("string literal is empty or too long")
        return value

    def _uuid(self, node: exp.Expression) -> None:
        value = self._string(node, casts=frozenset({"UUID"}))
        try:
            UUID(value)
        except ValueError as exc:
            raise SqlRejected("UUID literals are required for identifiers") from exc

    def _integer(self, node: exp.Expression) -> None:
        literal = self._literal(node)
        if literal.is_string or not str(literal.this).isdigit():
            raise SqlRejected("a non-negative integer literal is required")

    def _time(self, node: exp.Expression) -> None:
        self._string(node, casts=frozenset({"TIMESTAMPTZ", "TIMESTAMP", "DATE"}))

    def _json_array(self, node: exp.Expression) -> None:
        value = self._string(node, casts=frozenset({"JSONB"}))
        if len(value) > self._MAX_JSON_CHARS:
            raise SqlRejected("JSON literal is too large")
        try:
            decoded = json.loads(value)
        except ValueError as exc:
            raise SqlRejected("invalid JSON literal") from exc
        if not isinstance(decoded, list):
            raise SqlRejected("JSON filters must be array literals")

    def _validate_scalar_literal(self, column: str, node: exp.Expression) -> None:
        if column in self._spec.uuid_columns:
            self._uuid(node)
        elif column in self._spec.integer_columns:
            self._integer(node)
        elif column in self._spec.time_columns:
            self._time(node)
        elif column in self._spec.text_columns:
            self._string(node, casts=frozenset({"TEXT"}))
        else:
            raise SqlRejected(f"column {column!r} does not support scalar comparisons")

    def _validate_predicate(self, node: exp.Expression, *, budget: list[int]) -> None:
        while isinstance(node, exp.Paren):
            node = node.this
        if isinstance(node, (exp.And, exp.Or)):
            self._validate_predicate(node.this, budget=budget)
            self._validate_predicate(node.expression, budget=budget)
            return
        if isinstance(node, exp.Not):
            self._validate_predicate(node.this, budget=budget)
            return
        if isinstance(node, exp.Escape):
            raise SqlRejected("LIKE ESCAPE is not allowed")
        if isinstance(node, exp.Is):
            self._predicate_column(node.this)
            if not isinstance(node.expression, exp.Null):
                raise SqlRejected("IS predicates only support NULL")
            return
        if isinstance(node, self._COMPARISONS):
            column = self._predicate_column(node.this)
            self._validate_scalar_literal(column, node.expression)
            return
        if isinstance(node, (exp.Like, exp.ILike)):
            column = self._predicate_column(node.this)
            if column not in self._spec.text_columns:
                raise SqlRejected("LIKE predicates require a text column")
            self._string(node.expression, casts=frozenset({"TEXT"}))
            return
        if isinstance(node, exp.In):
            self._validate_in(node, budget=budget)
            return
        if isinstance(node, exp.Between):
            column = self._predicate_column(node.this)
            self._validate_scalar_literal(column, node.args.get("low"))
            self._validate_scalar_literal(column, node.args.get("high"))
            return
        if isinstance(node, exp.ArrayContainsAll):
            self._validate_json_containment(node)
            return
        if isinstance(node, exp.JSONBContains):
            column = self._predicate_column(node.this)
            if column != self._spec.json_key_column:
                raise SqlRejected("JSON key predicate is not exposed")
            self._string(node.expression)
            return
        raise SqlRejected(f"SQL predicate {type(node).__name__} is not allowed")

    def _validate_in(self, node: exp.In, *, budget: list[int]) -> None:
        if node.args.get("query") is not None:
            raise SqlRejected("subqueries are not allowed")
        column = self._predicate_column(node.this)
        values = node.expressions
        if not values or len(values) > budget[0]:
            raise SqlRejected("IN lists must be non-empty and bounded")
        budget[0] -= len(values)
        for value in values:
            self._validate_scalar_literal(column, value)

    def _validate_json_containment(self, node: exp.ArrayContainsAll) -> None:
        column = self._predicate_column(node.this)
        if column not in self._spec.json_columns:
            raise SqlRejected("JSON containment is not exposed on this column")
        self._json_array(node.expression)

    def _validate_order(self, order: exp.Order) -> None:
        for key, value in order.args.items():
            if key != "expressions" and value:
                raise SqlRejected(f"ORDER BY {key} is not allowed")
        if not order.expressions or len(order.expressions) > 4:
            raise SqlRejected("ORDER BY must list between one and four columns")
        for entry in order.expressions:
            if not isinstance(entry, exp.Ordered):
                raise SqlRejected("ORDER BY entries must be columns")
            self._validate_column(entry.this, self._spec.order_columns)
            for key, value in entry.args.items():
                if key not in ("this", "desc", "nulls_first", "with_fill"):
                    raise SqlRejected(f"ORDER BY {key} is not allowed")
                if key == "with_fill" and value:
                    raise SqlRejected("ORDER BY WITH FILL is not allowed")

    def _bound_limit(self, query: exp.Select) -> None:
        limit = query.args.get("limit")
        if limit is None:
            query.set("limit", exp.Limit(expression=exp.Literal.number(self._row_limit)))
            return
        if not isinstance(limit, exp.Limit):
            raise SqlRejected("LIMIT must be an integer literal")
        for key, value in limit.args.items():
            if key != "expression" and value:
                raise SqlRejected(f"LIMIT {key} is not allowed")
        value = limit.expression
        if not isinstance(value, exp.Literal) or value.is_string or not str(value.this).isdigit():
            raise SqlRejected("LIMIT must be a non-negative integer literal")
        if int(value.this) < 1:
            raise SqlRejected("LIMIT must be positive")
        limit.set("expression", exp.Literal.number(min(int(value.this), self._row_limit)))


class PostgresSelectPolicy:
    """Structural PostgreSQL SELECT allowlist and fixed-scope view rewriter.

    The policy accepts read-only metadata queries over the task-scoped
    ``memory_index`` view: explicit column projections, boolean predicates over
    exposed columns (equality, ordering comparisons, LIKE/ILIKE, IN, BETWEEN,
    NULL checks and JSONB tag/reference containment), ordering and a bounded
    LIMIT. Scope is never supplied by query parameters: the view derives tenant,
    task, actor and role from the transaction-local settings injected by
    :class:`PostgresMemoryQuery` and a read-only database role.
    """

    _METADATA_COLUMNS = (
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
    )
    _PREDICATE_COLUMNS = frozenset(_METADATA_COLUMNS) | {"record_id"}
    _ORDER_COLUMNS = frozenset(_METADATA_COLUMNS) | {"record_id"}
    _TEXT_COLUMNS = frozenset({"reason", "summary", "actor_id", "content_sha256", "provenance"})
    _UUID_COLUMNS = frozenset({"index_id", "record_id"})
    _TIME_COLUMNS = frozenset({"created_at"})
    _INTEGER_COLUMNS = frozenset({"version"})
    _JSON_COLUMNS = frozenset({"tags", "record_refs"})

    def __init__(self, identity: ActorIdentity, session_id: UUID, *, row_limit: int) -> None:
        self.identity = identity
        self.session_id = session_id
        self._row_limit = row_limit
        self._compiler = ScopedSelectCompiler(
            SelectPolicySpec(
                table_name="memory_index",
                view_schema="mcp_memory",
                view_name="memory_index_scoped",
                columns=self._METADATA_COLUMNS,
                predicate_columns=self._PREDICATE_COLUMNS,
                order_columns=self._ORDER_COLUMNS,
                text_columns=self._TEXT_COLUMNS,
                uuid_columns=self._UUID_COLUMNS,
                time_columns=self._TIME_COLUMNS,
                integer_columns=self._INTEGER_COLUMNS,
                json_columns=self._JSON_COLUMNS,
                json_key_column="tags",
            ),
            row_limit,
        )

    def compile(self, sql: str) -> CompiledSelect:
        return self._compiler.compile(sql)


class PostgresArchiveSelectPolicy:
    """AST allowlist for canonical raw archive SQL over ``canonical_archive``.

    Reuses the exact single-SELECT validation rules of :class:`PostgresSelectPolicy`
    (no DML/DDL, multi-statement, cross-schema/base tables, aliases, functions,
    subqueries, UNION/JOIN, ``SELECT *`` or JSON operators) while exposing canonical
    archive columns and rewriting ``FROM canonical_archive`` to the fixed-scope
    ``security_barrier`` view ``mcp_memory.raw_archive_canonical_scoped``.
    """

    _COLUMNS = (
        "record_id",
        "sequence",
        "kind",
        "run_id",
        "actor_kind",
        "actor_id",
        "role",
        "sha256",
        "byte_length",
        "content_text",
        "created_at",
        "provenance",
    )
    _TEXT_COLUMNS = frozenset(
        {"kind", "run_id", "actor_kind", "actor_id", "role", "sha256", "content_text", "provenance"}
    )
    _INTEGER_COLUMNS = frozenset({"sequence", "byte_length"})

    def __init__(self, identity: ActorIdentity, session_id: UUID, *, row_limit: int) -> None:
        self.identity = identity
        self.session_id = session_id
        self._compiler = ScopedSelectCompiler(
            SelectPolicySpec(
                table_name="canonical_archive",
                view_schema="mcp_memory",
                view_name="raw_archive_canonical_scoped",
                columns=self._COLUMNS,
                predicate_columns=frozenset(self._COLUMNS),
                order_columns=frozenset(self._COLUMNS),
                text_columns=self._TEXT_COLUMNS,
                uuid_columns=frozenset({"record_id"}),
                time_columns=frozenset({"created_at"}),
                integer_columns=self._INTEGER_COLUMNS,
            ),
            row_limit,
        )

    def compile(self, sql: str) -> CompiledSelect:
        return self._compiler.compile(sql)
