from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from sqlglot import exp, parse
from sqlglot.errors import ParseError

from runtime.app.memory.errors import MemorySqlRejected
from runtime.app.memory.records import ActorRecordFilter


@dataclass(frozen=True)
class ScopedView:
    """Allowlisted logical view exposed to memory_query with runtime scope injection."""

    name: str
    relation: str
    columns: tuple[str, ...]
    predicate_columns: frozenset[str]
    order_columns: frozenset[str]
    text_columns: frozenset[str]
    uuid_columns: frozenset[str]
    time_columns: frozenset[str]
    integer_columns: frozenset[str]
    boolean_columns: frozenset[str]
    json_columns: frozenset[str]
    allow_aggregates: bool
    group_columns: frozenset[str]
    scope_mode: str
    json_key_column: str | None = None


@dataclass(frozen=True)
class CompiledSelect:
    sql: str


@dataclass(frozen=True)
class MemorySqlScope:
    tenant_id: UUID
    session_id: UUID
    owner_id: UUID
    record_filter: ActorRecordFilter
    card_filter: ActorRecordFilter | None


_CANONICAL_COLUMNS = (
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
_CANONICAL_TEXT = frozenset(
    {
        "kind",
        "run_id",
        "actor_kind",
        "actor_id",
        "role",
        "sha256",
        "content_text",
        "provenance",
    }
)
_CANONICAL_ARCHIVE_VIEW = ScopedView(
    name="canonical_archive",
    relation="runtime_memory.canonical_archive",
    columns=_CANONICAL_COLUMNS,
    predicate_columns=frozenset(_CANONICAL_COLUMNS),
    order_columns=frozenset(_CANONICAL_COLUMNS),
    text_columns=_CANONICAL_TEXT,
    uuid_columns=frozenset({"record_id"}),
    time_columns=frozenset({"created_at"}),
    integer_columns=frozenset({"sequence", "byte_length"}),
    boolean_columns=frozenset(),
    json_columns=frozenset(),
    allow_aggregates=True,
    group_columns=frozenset({"kind", "actor_kind", "actor_id", "role", "run_id"}),
    scope_mode="archive",
)

_CARD_COLUMNS = (
    "card_id",
    "key",
    "version",
    "kind",
    "value",
    "refs",
    "tags",
    "pinned",
    "actor_kind",
    "actor_id",
    "content_sha256",
    "created_at",
    "provenance",
)
_CARD_HISTORY_COLUMNS = (
    "card_id",
    "key",
    "version",
    "kind",
    "value",
    "refs",
    "tags",
    "pinned",
    "state",
    "superseded_by",
    "valid_to",
    "idempotency_key",
    "actor_kind",
    "actor_id",
    "content_sha256",
    "created_at",
    "provenance",
)
_CARD_TEXT = frozenset(
    {
        "key",
        "kind",
        "value",
        "actor_kind",
        "actor_id",
        "content_sha256",
        "provenance",
    }
)
_CARD_HISTORY_TEXT = _CARD_TEXT | {"state", "idempotency_key"}
_MEMORY_CARD_VIEW = ScopedView(
    name="memory_card",
    relation="runtime_memory.memory_card_active",
    columns=_CARD_COLUMNS,
    predicate_columns=frozenset(_CARD_COLUMNS),
    order_columns=frozenset(_CARD_COLUMNS),
    text_columns=_CARD_TEXT,
    uuid_columns=frozenset({"card_id"}),
    time_columns=frozenset({"created_at"}),
    integer_columns=frozenset({"version"}),
    boolean_columns=frozenset({"pinned"}),
    json_columns=frozenset({"refs", "tags"}),
    allow_aggregates=True,
    group_columns=frozenset({"key", "kind", "actor_kind", "actor_id", "pinned"}),
    scope_mode="card",
    json_key_column="tags",
)
_MEMORY_CARD_HISTORY_VIEW = ScopedView(
    name="memory_card_history",
    relation="runtime_memory.memory_card_history",
    columns=_CARD_HISTORY_COLUMNS,
    predicate_columns=frozenset(_CARD_HISTORY_COLUMNS),
    order_columns=frozenset(_CARD_HISTORY_COLUMNS),
    text_columns=_CARD_HISTORY_TEXT,
    uuid_columns=frozenset({"card_id", "superseded_by"}),
    time_columns=frozenset({"created_at", "valid_to"}),
    integer_columns=frozenset({"version"}),
    boolean_columns=frozenset({"pinned"}),
    json_columns=frozenset({"refs", "tags"}),
    allow_aggregates=True,
    group_columns=frozenset(
        {"key", "kind", "actor_kind", "actor_id", "pinned", "state"}
    ),
    scope_mode="card",
    json_key_column="tags",
)
MEMORY_SQL_VIEWS: dict[str, ScopedView] = {
    view.name: view
    for view in (
        _CANONICAL_ARCHIVE_VIEW,
        _MEMORY_CARD_VIEW,
        _MEMORY_CARD_HISTORY_VIEW,
    )
}


class SelectValidator:
    """Structural PostgreSQL SELECT allowlist for one scoped memory view."""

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
    _REJECTED_QUERY_VALUES = ("kind", "hint", "distinct", "operation_modifiers")
    _COMPARISONS = (exp.EQ, exp.NEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
    _MAX_IN_LITERALS = 50
    _MAX_LITERAL_CHARS = 4096
    _MAX_JSON_CHARS = 8192

    def __init__(self, view: ScopedView, limit_cap: int) -> None:
        self._view = view
        self._limit_cap = limit_cap

    def validate_and_bound(self, query: exp.Select) -> None:
        self._validate(query)
        self._bound_limit(query)

    def _validate(self, query: exp.Select) -> None:
        allowed_keys = (
            self._QUERY_KEYS | {"group"}
            if self._view.allow_aggregates
            else self._QUERY_KEYS
        )
        for key, value in query.args.items():
            if value is None:
                continue
            if key not in allowed_keys:
                raise MemorySqlRejected(f"SELECT {key} is not allowed")
        for key in self._REJECTED_QUERY_VALUES:
            if query.args.get(key):
                raise MemorySqlRejected(f"SELECT {key} is not allowed")
        self._reject_comments(query)
        source = query.args.get("from_")
        if not isinstance(source, exp.From) or not isinstance(source.this, exp.Table):
            raise MemorySqlRejected(f"one {self._view.name} view is required")
        table = source.this
        if (
            table.name != self._view.name
            or table.db
            or table.catalog
            or table.alias
        ):
            raise MemorySqlRejected(
                f"only the unqualified {self._view.name} view is allowed"
            )
        if not query.expressions:
            raise MemorySqlRejected("an explicit projection is required")
        group_names = self._validate_group(query.args.get("group"))
        has_count = any(
            self._is_count_projection(projection) for projection in query.expressions
        )
        aggregate_query = group_names is not None or has_count
        if aggregate_query and not self._view.allow_aggregates:
            raise MemorySqlRejected("aggregate queries are not allowed on this view")
        output_names: set[str] = set()
        for projection in query.expressions:
            if not self._view.allow_aggregates:
                if not isinstance(projection, exp.Column):
                    raise MemorySqlRejected(
                        "only explicit metadata columns may be returned"
                    )
                self._validate_column(projection, self._view.columns)
                continue
            if isinstance(projection, exp.Column):
                name = self._validate_column(projection, self._view.columns)
                if aggregate_query and name not in (group_names or frozenset()):
                    raise MemorySqlRejected(
                        "non-aggregated projection must appear in GROUP BY"
                    )
                output_names.add(name)
                continue
            count_node, alias = self._count_projection_node(projection)
            self._validate_count(count_node)
            name = alias or "count"
            if alias is not None and alias in self._view.columns:
                raise MemorySqlRejected("aggregate alias conflicts with a column name")
            output_names.add(name)
        where = query.args.get("where")
        if where is not None:
            if not isinstance(where, exp.Where):
                raise MemorySqlRejected("invalid WHERE clause")
            self._validate_predicate(where.this, budget=[self._MAX_IN_LITERALS])
        order = query.args.get("order")
        if order is not None:
            allowed_order = (
                self._view.order_columns
                if not aggregate_query
                else frozenset(output_names | (group_names or set()))
            )
            self._validate_order(order, allowed_order)

    def _is_count_projection(self, projection: exp.Expression) -> bool:
        if isinstance(projection, exp.Count):
            return True
        return (
            self._view.allow_aggregates
            and isinstance(projection, exp.Alias)
            and isinstance(projection.this, exp.Count)
        )

    def _count_projection_node(
        self, projection: exp.Expression
    ) -> tuple[exp.Expression, str | None]:
        if isinstance(projection, exp.Count):
            return projection, None
        if isinstance(projection, exp.Alias):
            for key, value in projection.args.items():
                if key not in ("this", "alias") and value:
                    raise MemorySqlRejected(f"alias {key} is not allowed")
            alias_expr = projection.args.get("alias")
            if not isinstance(alias_expr, exp.Identifier) or not alias_expr.name:
                raise MemorySqlRejected("aggregate alias must be a plain identifier")
            if len(alias_expr.name) > 63 or not alias_expr.name.isascii():
                raise MemorySqlRejected(
                    "aggregate alias must be ASCII and <= 63 chars"
                )
            return projection.this, alias_expr.name
        raise MemorySqlRejected("only metadata columns and COUNT projections are allowed")

    def _validate_count(self, node: exp.Expression) -> None:
        if type(node) is not exp.Count:
            raise MemorySqlRejected("only plain COUNT(*) or COUNT(column) is allowed")
        for key, value in node.args.items():
            if key not in ("this", "big_int", "expressions") and value:
                raise MemorySqlRejected(f"COUNT {key} is not allowed")
        if node.args.get("expressions"):
            raise MemorySqlRejected("multi-argument COUNT is not allowed")
        arg = node.args.get("this")
        if isinstance(arg, exp.Star):
            if any(value for value in arg.args.values()):
                raise MemorySqlRejected("COUNT(*) qualifiers are not allowed")
            return
        if isinstance(arg, exp.Column):
            self._validate_column(arg, self._view.predicate_columns)
            return
        raise MemorySqlRejected("COUNT only accepts * or an exposed column")

    def _validate_group(self, group: exp.Expression | None) -> frozenset[str] | None:
        if group is None:
            return None
        if not self._view.allow_aggregates or not isinstance(group, exp.Group):
            raise MemorySqlRejected("GROUP BY is not allowed on this view")
        for key, value in group.args.items():
            if key != "expressions" and value:
                raise MemorySqlRejected(f"GROUP BY {key} is not allowed")
        expressions = group.expressions
        if not expressions or len(expressions) > 4:
            raise MemorySqlRejected("GROUP BY must list between one and four columns")
        names = [
            self._validate_column(item, self._view.group_columns)
            for item in expressions
        ]
        if len(set(names)) != len(names):
            raise MemorySqlRejected("GROUP BY columns must be distinct")
        return frozenset(names)

    def _reject_comments(self, query: exp.Select) -> None:
        for node in query.walk():
            if node.comments or node.args.get("_comments"):
                raise MemorySqlRejected("SQL comments are not allowed")

    def _validate_column(
        self, column: exp.Column, allowed: frozenset[str] | tuple[str, ...]
    ) -> str:
        if not isinstance(column, exp.Column):
            raise MemorySqlRejected("only exposed columns may be referenced")
        if column.table or column.db or column.catalog:
            raise MemorySqlRejected("qualified columns are not allowed")
        name = column.name
        if name not in allowed:
            raise MemorySqlRejected(f"column {name!r} is not exposed by {self._view.name}")
        return name

    def _predicate_column(self, node: exp.Expression) -> str:
        return self._validate_column(node, self._view.predicate_columns)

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
                raise MemorySqlRejected("only validated literal casts are allowed")
            node = node.this
        if not isinstance(node, exp.Literal):
            raise MemorySqlRejected("comparisons require literal values")
        return node

    def _string(
        self, node: exp.Expression, *, casts: frozenset[str] = frozenset()
    ) -> str:
        literal = self._literal(node, casts=casts)
        if not literal.is_string:
            raise MemorySqlRejected("a string literal is required")
        value = str(literal.this)
        if not value or len(value) > self._MAX_LITERAL_CHARS:
            raise MemorySqlRejected("string literal is empty or too long")
        return value

    def _uuid(self, node: exp.Expression) -> None:
        value = self._string(node, casts=frozenset({"UUID"}))
        try:
            UUID(value)
        except ValueError as exc:
            raise MemorySqlRejected("UUID literals are required for identifiers") from exc

    def _integer(self, node: exp.Expression) -> None:
        literal = self._literal(node)
        if literal.is_string or not str(literal.this).isdigit():
            raise MemorySqlRejected("a non-negative integer literal is required")

    def _time(self, node: exp.Expression) -> None:
        self._string(node, casts=frozenset({"TIMESTAMPTZ", "TIMESTAMP", "DATE"}))

    def _boolean(self, node: exp.Expression) -> None:
        if not isinstance(node, exp.Boolean):
            raise MemorySqlRejected("a boolean literal is required")

    def _json_array(self, node: exp.Expression) -> None:
        value = self._string(node, casts=frozenset({"JSONB"}))
        if len(value) > self._MAX_JSON_CHARS:
            raise MemorySqlRejected("JSON literal is too large")
        try:
            decoded = json.loads(value)
        except ValueError as exc:
            raise MemorySqlRejected("invalid JSON literal") from exc
        if not isinstance(decoded, list):
            raise MemorySqlRejected("JSON filters must be array literals")

    def _validate_scalar_literal(self, column: str, node: exp.Expression) -> None:
        if column in self._view.boolean_columns:
            self._boolean(node)
        elif column in self._view.uuid_columns:
            self._uuid(node)
        elif column in self._view.integer_columns:
            self._integer(node)
        elif column in self._view.time_columns:
            self._time(node)
        elif column in self._view.text_columns:
            self._string(node, casts=frozenset({"TEXT"}))
        else:
            raise MemorySqlRejected(f"column {column!r} does not support scalar comparisons")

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
            raise MemorySqlRejected("LIKE ESCAPE is not allowed")
        if isinstance(node, exp.Is):
            column = self._predicate_column(node.this)
            expression = node.expression
            if isinstance(expression, exp.Null):
                return
            if column in self._view.boolean_columns and isinstance(expression, exp.Boolean):
                return
            raise MemorySqlRejected("IS predicates only support NULL or booleans")
        if isinstance(node, self._COMPARISONS):
            column = self._predicate_column(node.this)
            if column in self._view.boolean_columns and not isinstance(
                node, (exp.EQ, exp.NEQ)
            ):
                raise MemorySqlRejected(
                    "boolean columns only support equality comparisons"
                )
            self._validate_scalar_literal(column, node.expression)
            return
        if isinstance(node, (exp.Like, exp.ILike)):
            column = self._predicate_column(node.this)
            if column not in self._view.text_columns:
                raise MemorySqlRejected("LIKE predicates require a text column")
            self._string(node.expression, casts=frozenset({"TEXT"}))
            return
        if isinstance(node, exp.In):
            self._validate_in(node, budget=budget)
            return
        if isinstance(node, exp.Between):
            column = self._predicate_column(node.this)
            if column in self._view.boolean_columns:
                raise MemorySqlRejected("BETWEEN is not supported on boolean columns")
            self._validate_scalar_literal(column, node.args.get("low"))
            self._validate_scalar_literal(column, node.args.get("high"))
            return
        if isinstance(node, exp.ArrayContainsAll):
            self._validate_json_containment(node)
            return
        if isinstance(node, exp.JSONBContains):
            column = self._predicate_column(node.this)
            if column != self._view.json_key_column:
                raise MemorySqlRejected("JSON key predicate is not exposed")
            self._string(node.expression)
            return
        raise MemorySqlRejected(f"SQL predicate {type(node).__name__} is not allowed")

    def _validate_in(self, node: exp.In, *, budget: list[int]) -> None:
        if node.args.get("query") is not None:
            raise MemorySqlRejected("subqueries are not allowed")
        column = self._predicate_column(node.this)
        values = node.expressions
        if not values or len(values) > budget[0]:
            raise MemorySqlRejected("IN lists must be non-empty and bounded")
        budget[0] -= len(values)
        for value in values:
            self._validate_scalar_literal(column, value)

    def _validate_json_containment(self, node: exp.ArrayContainsAll) -> None:
        column = self._predicate_column(node.this)
        if column not in self._view.json_columns:
            raise MemorySqlRejected("JSON containment is not exposed on this column")
        self._json_array(node.expression)

    def _validate_order(
        self, order: exp.Order, allowed: frozenset[str] | None = None
    ) -> None:
        for key, value in order.args.items():
            if key != "expressions" and value:
                raise MemorySqlRejected(f"ORDER BY {key} is not allowed")
        if not order.expressions or len(order.expressions) > 4:
            raise MemorySqlRejected("ORDER BY must list between one and four columns")
        for entry in order.expressions:
            if not isinstance(entry, exp.Ordered):
                raise MemorySqlRejected("ORDER BY entries must be columns")
            self._validate_column(
                entry.this,
                self._view.order_columns if allowed is None else allowed,
            )
            for key, value in entry.args.items():
                if key not in ("this", "desc", "nulls_first", "with_fill"):
                    raise MemorySqlRejected(f"ORDER BY {key} is not allowed")
                if key == "with_fill" and value:
                    raise MemorySqlRejected("ORDER BY WITH FILL is not allowed")

    def _bound_limit(self, query: exp.Select) -> None:
        limit = query.args.get("limit")
        if limit is None:
            query.set("limit", exp.Limit(expression=exp.Literal.number(self._limit_cap)))
            return
        if not isinstance(limit, exp.Limit):
            raise MemorySqlRejected("LIMIT must be an integer literal")
        for key, value in limit.args.items():
            if key != "expression" and value:
                raise MemorySqlRejected(f"LIMIT {key} is not allowed")
        value = limit.expression
        if (
            not isinstance(value, exp.Literal)
            or value.is_string
            or not str(value.this).isdigit()
        ):
            raise MemorySqlRejected("LIMIT must be a non-negative integer literal")
        if int(value.this) < 1:
            raise MemorySqlRejected("LIMIT must be positive")
        limit.set(
            "expression", exp.Literal.number(min(int(value.this), self._limit_cap))
        )


class MemorySqlCompiler:
    """Compiles an allowlisted SELECT with runtime scope injected as a subquery."""

    def __init__(
        self,
        views: Mapping[str, ScopedView],
        scope: MemorySqlScope,
        limit_cap: int,
    ) -> None:
        self._views = views
        self._scope = scope
        self._limit_cap = limit_cap

    def compile(self, sql: str) -> CompiledSelect:
        if "\x00" in sql:
            raise MemorySqlRejected("NUL bytes are not allowed")
        if sql.count(";") > (1 if sql.rstrip().endswith(";") else 0):
            raise MemorySqlRejected("multiple SQL statements are not allowed")
        try:
            statements = parse(sql, read="postgres")
        except ParseError as exc:
            raise MemorySqlRejected("invalid PostgreSQL SELECT") from exc
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            raise MemorySqlRejected("exactly one SELECT statement is required")
        query = statements[0]
        source = query.args.get("from_")
        if not isinstance(source, exp.From) or not isinstance(source.this, exp.Table):
            raise MemorySqlRejected(
                "one of canonical_archive, memory_card or memory_card_history is required"
            )
        table_name = source.this.name
        view = self._views.get(table_name)
        if view is None:
            raise MemorySqlRejected(
                "only canonical_archive, memory_card or memory_card_history views are allowed"
            )
        SelectValidator(view, self._limit_cap).validate_and_bound(query)
        subquery = self._scoped_subquery(view)
        source.set(
            "this",
            exp.Subquery(
                this=subquery,
                alias=exp.TableAlias(this=exp.to_identifier(view.name)),
            ),
        )
        return CompiledSelect(sql=query.sql(dialect="postgres"))

    def _scoped_subquery(self, view: ScopedView) -> exp.Select:
        scope = self._scope
        conditions: list[exp.Expression] = [
            exp.column("tenant_id").eq(exp.Literal.string(str(scope.tenant_id))),
            exp.column("session_id").eq(exp.Literal.string(str(scope.session_id))),
        ]
        if view.scope_mode == "archive":
            conditions.append(
                exp.column("user_id").eq(exp.Literal.string(str(scope.owner_id)))
            )
            self._append_actor_filter(conditions, scope.record_filter)
        elif scope.card_filter is not None:
            self._append_actor_filter(conditions, scope.card_filter)
        return (
            exp.select(*[exp.column(column) for column in view.columns])
            .from_(exp.to_table(view.relation))
            .where(exp.and_(*conditions))
        )

    @staticmethod
    def _append_actor_filter(
        conditions: list[exp.Expression], actor_filter: ActorRecordFilter
    ) -> None:
        if actor_filter.runtime_actors_only:
            conditions.append(
                exp.column("actor_kind").isin(
                    exp.Literal.string("main_assistant"), exp.Literal.string("teammate")
                )
            )
            conditions.append(exp.column("actor_id").neq(exp.Literal.string("")))
            return
        conditions.append(
            exp.column("actor_kind").eq(
                exp.Literal.string(str(actor_filter.actor_kind or ""))
            )
        )
        conditions.append(
            exp.column("actor_id").eq(exp.Literal.string(str(actor_filter.actor_id or "")))
        )
