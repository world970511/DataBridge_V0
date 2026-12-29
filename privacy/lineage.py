"""
SQL의 컬럼 계보를 분석해 개인정보가 옮겨 가는 컬럼을 찾는 모듈 (DB 의존 없음).

배치와 승인된 SQL은 원본을 읽으므로 `고객명 AS c1`처럼 이름을 바꾸면 결과 테이블만 보고는
개인정보인지 알 수 없습니다. SQL을 해석해 원본 컬럼의 개인정보 종류를 결과 컬럼이 이어받게 합니다.

    - 가공한 값(LEFT, ||, MAX 등)도 이어받습니다.
    - COUNT, LENGTH, 비교식처럼 원래 값을 알 수 없는 결과는 이어받지 않습니다.
    - 해석할 수 없는 SQL은 LineageError를 발생시키며, 호출한 쪽이 안전하게 처리해야 합니다.
"""

from dataclasses import dataclass, field
from typing import Iterable, Optional

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, build_scope

DERIVED = "derived"  # 여러 종류가 섞였거나 정확한 종류를 알 수 없는 값
_DIALECT = "postgres"

# 결과에서 원래 값을 알 수 없는 식
_OPAQUE = (exp.Count, exp.Predicate, exp.Connector, exp.Not, exp.Length)
# 테이블 내용을 바꾸지 않는 문
_HARMLESS = (exp.Set, exp.Transaction, exp.Commit, exp.Analyze, exp.Comment, exp.Semicolon)
# 문자열로 받은 SQL이나 테이블을 읽어 계보를 알 수 없는 함수
DYNAMIC_FUNCTIONS = frozenset({
    "query_to_xml", "query_to_xml_and_xmlschema", "table_to_xml", "table_to_xml_and_xmlschema",
    "cursor_to_xml", "schema_to_xml", "database_to_xml", "dblink",
})
_HARMLESS_COMMANDS = {"ANALYZE", "VACUUM", "REFRESH", "SET", "RESET", "LOCK"}


class LineageError(Exception):
    """SQL의 컬럼 계보를 해석할 수 없는 경우."""


@dataclass
class Lineage:
    """SQL 하나(여러 문장 가능)의 분석 결과."""
    targets: set[str] = field(default_factory=set)              # 내용이나 구조가 바뀌는 테이블
    created: set[str] = field(default_factory=set)              # 새로 만들어지는 테이블
    kinds: dict[str, dict[str, str]] = field(default_factory=dict)  # 이어받을 {테이블: {컬럼: 종류}}


def analyze(
    sql: str,
    schema: dict[str, list[str]],
    pii: dict[str, dict[str, str]],
    views: Optional[dict[str, str]] = None,
    functions: Iterable[str] = (),
) -> Lineage:
    """
    Args:
        schema: 실행 전 public 스키마의 {테이블/뷰: [컬럼, ...]}.
        pii: 실행 전 {테이블: {컬럼: 개인정보 종류}}.
        views: {뷰 이름: 정의 SQL}.
        functions: 사용자 정의 함수. 안에서 무엇을 읽는지 알 수 없으므로 사용하면 LineageError.
    """
    try:
        analyzer = _Analyzer(schema, pii, views or {}, functions)
        for statement in sqlglot.parse(sql, dialect=_DIALECT):
            if statement is not None:
                analyzer.run(statement)
        return analyzer.result
    except LineageError:
        raise
    except Exception as e:  # 파서와 옵티마이저는 다양한 예외를 발생시킴
        raise LineageError(str(e)) from e


def _merge(kinds: Iterable[Optional[str]]) -> Optional[str]:
    found = {kind for kind in kinds if kind}
    if len(found) > 1:
        found.discard("text")
    return found.pop() if len(found) == 1 else (DERIVED if found else None)


class _Analyzer:
    def __init__(self, schema, pii, views, functions):
        self.functions = DYNAMIC_FUNCTIONS | {name.lower() for name in functions}
        self.schema = {table: list(columns) for table, columns in schema.items()}
        self.pii = {table: dict(columns) for table, columns in pii.items() if columns}
        self.views = dict(views)
        self.result = Lineage()

    # ── 문장별 처리 ──

    def run(self, statement: exp.Expression):
        statement = normalize_identifiers(statement, dialect=_DIALECT)
        self._reject_opaque_functions(statement)
        for table in statement.find_all(exp.Table):
            schema_name = table.db
            if schema_name in ("", "public"):
                table.set("db", None)
                table.set("catalog", None)
            else:
                # masked 등 다른 스키마에는 원본 개인정보가 없음
                table.set("this", exp.to_identifier(f"{schema_name}.{table.name}", quoted=True))
                table.set("db", None)

        if isinstance(statement, exp.Create):
            self._create(statement)
        elif isinstance(statement, exp.Insert):
            self._insert(statement)
        elif isinstance(statement, exp.Update):
            self._update(statement)
        elif isinstance(statement, exp.Alter):
            self._alter(statement)
        elif isinstance(statement, exp.Drop):
            self._drop(statement)
        elif isinstance(statement, (exp.Delete, exp.TruncateTable)):
            self._reject_nested_writes(statement)
            tables = statement.expressions or [statement.this]
            self.result.targets.update(t.name for t in tables if isinstance(t, exp.Table))
        elif isinstance(statement, exp.Query):
            self._select(statement)
        elif isinstance(statement, _HARMLESS):
            pass
        elif isinstance(statement, exp.Command) and str(statement.this).upper() in _HARMLESS_COMMANDS:
            pass
        else:
            raise LineageError(f"지원하지 않는 문: {type(statement).__name__}")

    def _reject_opaque_functions(self, statement: exp.Expression):
        for function in statement.find_all(exp.Anonymous):
            if function.name.lower() in self.functions:
                raise LineageError(f"내용을 알 수 없는 함수: {function.name}")

    def _reject_nested_writes(self, statement: exp.Expression):
        for node in statement.find_all(exp.Insert, exp.Update, exp.Delete, exp.Merge):
            if node is not statement:
                raise LineageError("WITH 절 안의 데이터 변경")

    def _create(self, statement: exp.Create):
        kind = (statement.args.get("kind") or "").upper()
        if kind in ("INDEX", "SCHEMA", "SEQUENCE", "EXTENSION"):
            return
        if kind not in ("TABLE", "VIEW"):
            raise LineageError(f"지원하지 않는 CREATE {kind}")

        self._reject_nested_writes(statement)
        target, names = statement.this, []
        if isinstance(target, exp.Schema):
            names = [c.name for c in target.expressions if isinstance(c, (exp.ColumnDef, exp.Identifier))]
            target = target.this
        if statement.args.get("exists") and target.name in self.schema:
            return

        query = statement.expression
        if query is None:
            self._define(target.name, [(name, None) for name in names])
        else:
            outputs = self._outputs(query.unnest() if isinstance(query, exp.Subquery) else query)
            names += [name for name, _ in outputs[len(names):]]
            self._define(target.name, [(name, kind) for name, (_, kind) in zip(names, outputs)])

    def _select(self, statement: exp.Query):
        self._reject_nested_writes(statement)
        into = statement.args.get("into")
        if into:
            query = statement.copy()
            query.set("into", None)
            self._define(into.this.name, self._outputs(query))

    def _define(self, table: str, columns: list[tuple[str, Optional[str]]]):
        """새 테이블의 컬럼과 개인정보 종류를 등록."""
        self.schema[table] = [name for name, _ in columns]
        self.views.pop(table, None)
        self.pii.pop(table, None)
        self.result.kinds.pop(table, None)
        self.result.targets.add(table)
        self.result.created.add(table)
        self._add(table, columns)

    def _add(self, table: str, columns: Iterable[tuple[str, Optional[str]]]):
        """테이블에 개인정보가 들어간 컬럼을 추가."""
        self.result.targets.add(table)
        for name, kind in columns:
            if not kind:
                continue
            for store in (self.pii, self.result.kinds):
                known = store.setdefault(table, {})
                known[name] = _merge([known.get(name), kind])

    def _insert(self, statement: exp.Insert):
        self._reject_nested_writes(statement)
        target, names = statement.this, None
        if isinstance(target, exp.Schema):
            names = [column.name for column in target.expressions]
            target = target.this
        table = target.name
        if names is None:
            names = self.schema.get(table)
        self.result.targets.add(table)

        query = statement.expression
        if query is None:  # DEFAULT VALUES
            return
        if isinstance(query, exp.Values):
            outputs = [
                ("", _merge(self._literal(value) for value in values))
                for values in zip(*(row.expressions for row in query.expressions))
            ]
        else:
            query = query.copy()
            with_ = statement.args.get("with_")
            if with_:
                query.set("with_", with_.copy())
            outputs = self._outputs(query)

        kinds = [kind for _, kind in outputs]
        if names is None or len(names) < len(kinds):
            if any(kinds):
                raise LineageError(f"컬럼을 알 수 없는 테이블: {table}")
            return
        inserted = dict(zip(names, kinds))
        self._add(table, inserted.items())

        conflict = statement.args.get("conflict")
        for assignment in (conflict.expressions if conflict else []):
            kind = _merge(
                inserted.get(column.name) if column.table == "excluded"
                else self.pii.get(table, {}).get(column.name)
                for column in assignment.expression.find_all(exp.Column)
            )
            self._add(table, [(assignment.this.name, kind)])

    def _literal(self, value: exp.Expression) -> Optional[str]:
        """VALUES 안의 값. 서브쿼리가 있을 때만 개인정보가 옮겨질 수 있음."""
        return _merge(
            kind for query in value.find_all(exp.Select) for _, kind in self._outputs(query)
        )

    def _update(self, statement: exp.Update):
        self._reject_nested_writes(statement)
        target = statement.this
        self.result.targets.add(target.name)
        names, values = [], []
        for index, assignment in enumerate(statement.expressions):
            if not isinstance(assignment, exp.EQ) or not isinstance(assignment.this, exp.Column):
                raise LineageError("지원하지 않는 UPDATE 형식")
            names.append(assignment.this.name)
            values.append(exp.alias_(assignment.expression.copy(), f"_v{index}"))

        # 같은 테이블을 읽는 SELECT로 바꿔 분석
        query = exp.select(*values).from_(target.copy())
        source = statement.args.get("from_")
        if source:
            query = query.join(source.this.copy(), join_type="cross")
        if statement.args.get("with_"):
            query.set("with_", statement.args["with_"].copy())
        self._add(target.name, zip(names, (kind for _, kind in self._outputs(query))))

    def _alter(self, statement: exp.Alter):
        table = statement.this.name
        self.result.targets.add(table)
        for action in statement.args.get("actions") or []:
            if isinstance(action, exp.AlterRename):
                self._rename_table(table, action.this.name)
            elif isinstance(action, exp.RenameColumn):
                old, new = action.this.name, action.args["to"].name
                self.schema[table] = [new if c == old else c for c in self.schema.get(table, [])]
                self._add(table, [(new, self.pii.get(table, {}).get(old))])

    def _rename_table(self, old: str, new: str):
        kinds = self.pii.pop(old, {})
        columns = self.schema.pop(old, [])
        self.result.kinds.pop(old, None)
        self._define(new, [(column, kinds.get(column)) for column in columns])

    def _drop(self, statement: exp.Drop):
        if (statement.args.get("kind") or "").upper() not in ("TABLE", "VIEW"):
            return
        for table in [statement.this, *statement.expressions]:
            if isinstance(table, exp.Table):
                self.result.targets.add(table.name)
                for store in (self.schema, self.pii, self.views, self.result.kinds):
                    store.pop(table.name, None)

    # ── 조회 결과의 컬럼별 종류 ──

    def _outputs(self, query: exp.Expression) -> list[tuple[str, Optional[str]]]:
        """조회문의 결과 컬럼을 [(이름, 개인정보 종류), ...]로 반환."""
        if not isinstance(query, exp.Query):
            raise LineageError(f"지원하지 않는 조회: {type(query).__name__}")
        for name in {table.name for table in query.find_all(exp.Table)} & set(self.views):
            self._expand_view(name)
        qualified = qualify(
            query.copy(),
            dialect=_DIALECT,
            schema={t: {c: "text" for c in columns} for t, columns in self.schema.items() if columns},
            validate_qualify_columns=False,
            quote_identifiers=False,
        )
        scope = build_scope(qualified)
        if scope is None:
            raise LineageError("조회 범위를 해석할 수 없음")
        return self._scope_outputs(scope, frozenset())

    def _expand_view(self, name: str):
        definition = self.views.pop(name)  # 먼저 제거하여 순환 참조를 막음
        query = normalize_identifiers(sqlglot.parse_one(definition, dialect=_DIALECT), dialect=_DIALECT)
        self._reject_opaque_functions(query)
        for table in query.find_all(exp.Table):
            table.set("db", None)
        kinds = [kind for _, kind in self._outputs(query)]
        found = {column: kind for column, kind in zip(self.schema.get(name, []), kinds) if kind}
        if found:
            self.pii[name] = {**found, **self.pii.get(name, {})}

    def _scope_outputs(self, scope: Scope, active: frozenset) -> list[tuple[str, Optional[str]]]:
        if id(scope) in active:  # 재귀 CTE의 자기 참조
            return []
        active = active | {id(scope)}

        if scope.set_operation_scopes:
            left, right = (self._scope_outputs(s, active) for s in scope.set_operation_scopes)
            return [
                (name, _merge([kind, right[i][1] if i < len(right) else None]))
                for i, (name, kind) in enumerate(left)
            ]
        if not isinstance(scope.expression, exp.Query):  # LATERAL 함수, UNNEST, VALUES
            kind = self._function_kind(scope.expression, scope.parent or scope, active)
            return [(column.name, kind) for column in scope.expression.selects]

        outputs = []
        for projection in scope.expression.selects:
            if projection.is_star:
                if self._has_pii(scope, active):
                    raise LineageError("펼칠 수 없는 *")
                continue
            kind = self._kind(projection, scope, active)
            if kind == "text" and not isinstance(projection.unalias(), exp.Column):
                kind = DERIVED  # 잘라낸 번호는 형식으로 찾을 수 없으므로 전체를 가림
            outputs.append((projection.alias_or_name, kind))
        return outputs

    def _kind(self, node: exp.Expression, scope: Scope, active: frozenset) -> Optional[str]:
        """식의 결과에 담기는 개인정보 종류."""
        if isinstance(node, _OPAQUE):
            return None
        if isinstance(node, (exp.Window, exp.Filter)):  # 정렬, 분할, 조건은 값에 담기지 않음
            return self._kind(node.this, scope, active)
        if isinstance(node, exp.TableColumn):  # 행 전체를 하나의 값으로 사용
            return DERIVED if self._has_pii(scope, active) else None
        if isinstance(node, exp.Column):
            return self._column_kind(node, scope, active)
        if isinstance(node, exp.Query):
            inner = node.unnest() if isinstance(node, exp.Subquery) else node
            for child in scope.subquery_scopes:
                if child.expression is inner:
                    return _merge(kind for _, kind in self._scope_outputs(child, active))
            return DERIVED if self._has_pii(scope, active) else None
        return _merge(self._kind(child, scope, active) for child in node.iter_expressions())

    def _column_kind(self, column: exp.Column, scope: Scope, active: frozenset) -> Optional[str]:
        current = scope
        while current is not None:  # 상관 서브쿼리는 바깥 범위의 테이블을 참조
            source = current.sources.get(column.table)
            if isinstance(source, exp.Table) and not isinstance(source.this, exp.Identifier):
                return self._function_kind(source.this, current, active)
            if isinstance(source, exp.Table):
                kinds = self.pii.get(source.name, {})
                if column.name in kinds:
                    return kinds[column.name]
                known = column.name in self.schema.get(source.name, [])
                return DERIVED if kinds and not known else None
            if isinstance(source, Scope) and source.expression is not None:
                if id(source) in active:
                    return None
                outputs = dict(self._scope_outputs(source, active))
                if column.name in outputs:
                    return outputs[column.name]
                if not isinstance(source.expression, exp.Query):
                    return self._function_kind(source.expression, current, active)
                return DERIVED if _merge(outputs.values()) or self._has_pii(source, active) else None
            current = current.parent
        return DERIVED if self._has_pii(scope, active) else None

    def _function_kind(self, node: exp.Expression, scope: Scope, active: frozenset) -> Optional[str]:
        """FROM 절의 함수. 인자로 컬럼이나 테이블을 받으면 그 값이 결과에 담길 수 있음."""
        reads = node.find(exp.Column, exp.TableColumn, exp.Query)
        return DERIVED if reads and self._has_pii(scope, active) else None

    def _has_pii(self, scope: Scope, active: frozenset) -> bool:
        """이 범위에서 읽는 테이블에 개인정보가 있는지 확인."""
        return any(table.name in self.pii for table in scope.expression.find_all(exp.Table)) or any(
            isinstance(source, Scope) and id(source) not in active
            and self._has_pii(source, active | {id(source)})
            for source in scope.sources.values()
        )
