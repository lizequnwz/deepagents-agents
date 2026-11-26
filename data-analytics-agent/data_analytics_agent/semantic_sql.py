"""Scope-aware catalog grounding for source SQL; never rewrites executed SQL.

Checks declared base objects, equality joins, selected canonical expressions,
plus direct aggregate fan-out. It is not a proof of business correctness.
"""

from __future__ import annotations

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.schema import MappingSchema

from data_analytics_agent.backends.validation import (
    SQLValidationError,
    validate_readonly_sql,
)
from data_analytics_agent.semantic_bindings import (
    column_key,
    parse_expression,
    table_key,
)


def _scalar(scope):
    node = scope.expression
    return (
        isinstance(node, exp.Select)
        and not node.args.get("group")
        and (
            not node.args.get("from_") or any(s.find(exp.AggFunc) for s in node.selects)
        )
        and not any(s.find(exp.Window) for s in node.selects)
    )


def _conjuncts(predicate):
    if predicate is None:
        return []
    while isinstance(predicate, exp.Paren):
        predicate = predicate.this
    if isinstance(predicate, exp.And):
        items = []
        for child in predicate.flatten():
            items.extend(_conjuncts(child))
        return items
    return [predicate]


def validate_semantic_sql(query, catalog, *, metric_names=(), relationship_names=None):
    statement = validate_readonly_sql(query, dialect=catalog.dialect)
    cte_names = {
        cte.alias_or_name.casefold()
        for cte in statement.find_all(exp.CTE)
        if cte.alias_or_name
    }
    for select in statement.find_all(exp.Select):
        has_star = any(
            isinstance(s, exp.Star) or (isinstance(s, exp.Column) and s.is_star)
            for s in select.selects
        )
        if not has_star:
            continue
        if select.find_ancestor(exp.Exists) is not None:
            continue
        direct_tables = [
            t
            for t in select.find_all(exp.Table)
            if t.find_ancestor(exp.Select) is select
        ]
        if direct_tables and all(
            not t.db and not t.catalog and t.name.casefold() in cte_names
            for t in direct_tables
        ):
            continue
        raise SQLValidationError("Select explicit declared fields instead of SELECT *.")
    metrics = list(dict.fromkeys(metric_names))
    unknown = set(metrics) - set(catalog.metrics)
    relationships = {r.name: r for r in catalog.relationships}
    unknown |= set(relationship_names or ()) - set(relationships)
    if unknown:
        raise SQLValidationError(
            f"Unknown exact semantic selections: {sorted(unknown)}"
        )
    allowed = (
        set(relationships) if relationship_names is None else set(relationship_names)
    )
    bindings = catalog.bindings
    tables = {}
    schema = MappingSchema(dialect=catalog.dialect)
    for dataset in catalog.datasets.values():
        table = exp.to_table(dataset.source)
        key = table_key(table, catalog.dialect)
        tables.setdefault(key, []).append(dataset.name)
    try:
        # Validate base objects before qualification can infer unknown schema.
        for scope in traverse_scope(statement):
            for source in scope.sources.values():
                if (
                    isinstance(source, exp.Table)
                    and table_key(source, catalog.dialect) not in tables
                ):
                    raise SQLValidationError(
                        f"Undeclared physical source {source.sql()}; discover an exact catalog source."
                    )
        # MappingSchema requires uniform nesting depth. Flatten only the validation
        # copy, preserving original aliases and exact approved physical identities.
        validation = statement.copy()
        internal = {}
        grounded_tables = {}
        for index, (key, names) in enumerate(tables.items()):
            table = exp.to_table(f'"__APP_SOURCE_{index}"')
            internal[key] = table
            grounded_tables[table_key(table, catalog.dialect)] = names
            schema.add_table(
                table,
                {
                    column.this.sql(dialect=catalog.dialect): "UNKNOWN"
                    for name in names
                    for field in catalog.datasets[name].fields
                    for column in parse_expression(
                        bindings.fields[name, field], catalog.dialect
                    ).find_all(exp.Column)
                },
            )
        for column in validation.find_all(exp.Column):
            if column.args.get("db") or column.args.get("catalog"):
                physical = exp.Table(
                    this=column.args["table"].copy(),
                    db=column.args.get("db"),
                    catalog=column.args.get("catalog"),
                )
                if table_key(physical, catalog.dialect) in internal:
                    column.set("db", None)
                    column.set("catalog", None)
        for scope in traverse_scope(validation):
            for source in scope.sources.values():
                if isinstance(source, exp.Table):
                    original_name = source.this.copy()
                    target = internal[table_key(source, catalog.dialect)]
                    source.set("this", target.this.copy())
                    source.set("db", None)
                    source.set("catalog", None)
                    if not source.args.get("alias"):
                        source.set("alias", exp.TableAlias(this=original_name))
        qualified = qualify(
            validation,
            dialect=catalog.dialect,
            schema=schema,
            infer_schema=False,
            expand_stars=False,
        )
        tables = grounded_tables
        scopes = list(traverse_scope(qualified))
    except SqlglotError as exc:
        raise SQLValidationError(
            f"SQL field grounding failed: {exc}. Retrieve exact field definitions."
        ) from exc

    def origin(scope, column, seen=frozenset()):
        """Trace only transparent column projections; never guess computed lineage."""
        key = (id(scope), column.table, column.name)
        if key in seen:
            return None
        source = scope.sources.get(column.table)
        if source is None and scope.parent is not None:
            return origin(scope.parent, column, seen | {key})
        if isinstance(source, exp.Table):
            names = tables.get(table_key(source, catalog.dialect), [])
            if len(names) != 1:
                names = [n for n in names if n.casefold() == column.table.casefold()]
            return (
                (names[0], column_key(column, catalog.dialect))
                if len(names) == 1
                else None
            )
        if isinstance(source, Scope) and isinstance(source.expression, exp.Select):
            for select in source.expression.selects:
                identifier = (
                    select.args.get("alias")
                    if isinstance(select, exp.Alias)
                    else select.this
                    if isinstance(select, exp.Column)
                    else None
                )
                if isinstance(identifier, exp.Identifier) and column_key(
                    exp.Column(this=identifier), catalog.dialect
                ) == column_key(column, catalog.dialect):
                    inner = select.this if isinstance(select, exp.Alias) else select
                    if isinstance(inner, exp.Column):
                        return origin(source, inner, seen | {key})
        return None

    def normalized(node, scope=None):
        copy = node.copy()
        for column in copy.find_all(exp.Column):
            resolved = (
                origin(scope, column)
                if scope
                else (column.table, column_key(column, catalog.dialect))
            )
            if resolved is None:
                return None
            column.set("table", exp.to_identifier(resolved[0].casefold()))
            column.set(
                "this",
                exp.to_identifier(resolved[1], quoted=catalog.dialect == "snowflake"),
            )
            column.set("db", None)
            column.set("catalog", None)
        # Compare normalized ASTs, preserving operator structure while ignoring
        # redundant parentheses introduced by safe field-expression expansion.
        for paren in list(copy.find_all(exp.Paren)):
            if paren is copy:
                copy = paren.this
            else:
                paren.replace(paren.this)
        for comm in reversed(list(copy.find_all(exp.Mul, exp.Add))):
            left_sql = comm.this.sql(dialect=catalog.dialect)
            right_sql = comm.expression.sql(dialect=catalog.dialect)
            if right_sql < left_sql:
                comm.set("this", comm.expression.copy())
                comm.set("expression", parse_expression(left_sql, catalog.dialect))
        for in_expr in list(copy.find_all(exp.In)):
            exprs = in_expr.expressions
            if exprs and all(isinstance(e, exp.Literal) for e in exprs):
                in_expr.set(
                    "expressions",
                    sorted(exprs, key=lambda e: e.sql(dialect=catalog.dialect)),
                )
        return copy

    def match_pairs(pairs):
        matched = []
        for aliases, actual in pairs.items():
            for relation in relationships.values():
                if relation.name not in allowed:
                    continue
                expected = set()
                for f, t in zip(
                    relation.from_columns, relation.to_columns, strict=True
                ):
                    a = parse_expression(
                        bindings.fields[relation.from_dataset, f], catalog.dialect
                    )
                    b = parse_expression(
                        bindings.fields[relation.to_dataset, t], catalog.dialect
                    )
                    if not isinstance(a, exp.Column) or not isinstance(b, exp.Column):
                        break
                    expected.add(
                        (
                            (relation.from_dataset, column_key(a, catalog.dialect)),
                            (relation.to_dataset, column_key(b, catalog.dialect)),
                        )
                    )
                else:
                    for reverse in (False, True):
                        oriented = (
                            {(b, a) for a, b in expected} if reverse else expected
                        )
                        if oriented <= actual:
                            matched.append((aliases, relation, reverse))
        return matched

    def unique_source(scope, alias, parent, keys):
        source = scope.sources.get(alias)
        if isinstance(source, exp.Table):
            pk = catalog.datasets[parent].primary_key
            return bool(pk) and set(pk) <= set(keys)
        if not isinstance(source, Scope) or not isinstance(
            source.expression, exp.Select
        ):
            return False
        selected = source.expression
        join_origins = {
            (
                parent,
                column_key(
                    parse_expression(bindings.fields[parent, k], catalog.dialect),
                    catalog.dialect,
                ),
            )
            for k in keys
        }
        group = selected.args.get("group")
        if group:
            origins = {
                origin(source, c) if isinstance(c, exp.Column) else None
                for c in group.expressions
            }
            return bool(origins) and None not in origins and origins <= join_origins
        if selected.args.get("distinct"):
            expressions = [
                c.this if isinstance(c, exp.Alias) else c for c in selected.selects
            ]
            origins = {
                origin(source, c) if isinstance(c, exp.Column) else None
                for c in expressions
            }
            return bool(origins) and None not in origins and origins <= join_origins
        if not selected.args.get("joins") and len(source.selected_sources) == 1:
            inner_alias = next(iter(source.selected_sources))
            return unique_source(source, inner_alias, parent, keys)
        return False

    used, warnings = set(), set()
    for scope in scopes:
        select = scope.expression
        if not isinstance(select, exp.Select):
            continue
        transitions = {}
        joins = select.args.get("joins") or []
        seen_aliases = [
            alias for alias in scope.selected_sources if alias not in {j.this.alias_or_name for j in joins}
        ]
        for join in joins:
            right = join.this.alias_or_name
            predicate = join.args.get("on")
            using_cols = join.args.get("using") or []
            if (
                predicate is None
                and not using_cols
                and join.args.get("kind") == "CROSS"
                and all(
                    isinstance(source, Scope) and _scalar(source)
                    for _, source in scope.selected_sources.values()
                )
            ):
                seen_aliases.append(right)
                continue
            if predicate is None and not using_cols:
                raise SQLValidationError(
                    "Join needs an explicit ON predicate over declared relationship keys.",
                    code="missing_join_keys",
                    details={"right_alias": right},
                    repair="Retrieve the selected relationships and use every physical key pair in ON. Build calendar grids and cross-products of non-scalar populations over named saved data, not warehouse joins.",
                )
            pairs = {}
            if using_cols:
                for ident in using_cols:
                    col_name = ident.name if isinstance(ident, exp.Identifier) else str(ident)
                    right_col = exp.Column(
                        this=exp.to_identifier(col_name),
                        table=exp.to_identifier(right),
                    )
                    b = origin(scope, right_col)
                    if not b:
                        continue
                    for left_alias in seen_aliases:
                        left_col = exp.Column(
                            this=exp.to_identifier(col_name),
                            table=exp.to_identifier(left_alias),
                        )
                        a = origin(scope, left_col)
                        if a:
                            pairs.setdefault((left_alias, right), set()).add((a, b))
            if predicate is not None:
                for condition in _conjuncts(predicate):
                    if not isinstance(condition, exp.EQ):
                        continue
                    left, other = condition.this, condition.expression
                    if (
                        not isinstance(left, exp.Column)
                        or not isinstance(other, exp.Column)
                        or left.table == other.table
                    ):
                        continue
                    if right not in (left.table, other.table):
                        continue
                    if other.table != right:
                        left, other = other, left
                    a, b = origin(scope, left), origin(scope, other)
                    if a and b:
                        pairs.setdefault((left.table, other.table), set()).add((a, b))
            seen_aliases.append(right)
            matched = match_pairs(pairs)
            if not matched:
                # Separately aggregated populations can share a grouping dimension
                # without requiring an invented self relationship in the catalog.
                for aliases, actual in pairs.items():
                    if not actual or any(a != b for a, b in actual):
                        continue
                    origins = {a for a, _ in actual}
                    parents = {parent for parent, _ in origins}
                    if len(parents) != 1 or not all(
                        isinstance(scope.sources.get(a), Scope) for a in aliases
                    ):
                        continue
                    parent = next(iter(parents))
                    keys = [
                        name
                        for name in catalog.datasets[parent].fields
                        if isinstance(
                            (
                                node := parse_expression(
                                    bindings.fields[parent, name], catalog.dialect
                                )
                            ),
                            exp.Column,
                        )
                        and (parent, column_key(node, catalog.dialect)) in origins
                    ]
                    if keys and all(
                        unique_source(scope, alias, parent, keys) for alias in aliases
                    ):
                        transitions.setdefault(aliases[0], []).append(
                            (aliases[1], True)
                        )
                        transitions.setdefault(aliases[1], []).append(
                            (aliases[0], True)
                        )
                        break
                else:
                    raise SQLValidationError(
                        "Join is not grounded in the selected declared relationships. Retrieve/select the correct relationship and all composite keys; computed join keys are unsupported.",
                        code="ungrounded_join",
                        details={
                            "right_alias": right,
                            "selected_relationships": sorted(allowed)[:20],
                        },
                        repair="Resolve exact relationship definitions; use all key pairs without computed transformations. Select an explicit route if alternatives exist.",
                    )
            for aliases, relation, reverse in matched:
                used.add(relation.name)
                parents = (
                    (relation.to_dataset, relation.from_dataset)
                    if reverse
                    else (relation.from_dataset, relation.to_dataset)
                )
                keys = (
                    (relation.to_columns, relation.from_columns)
                    if reverse
                    else (relation.from_columns, relation.to_columns)
                )
                for index in (0, 1):
                    opposite = 1 - index
                    unique = unique_source(
                        scope, aliases[opposite], parents[opposite], keys[opposite]
                    )
                    transitions.setdefault(aliases[index], []).append(
                        (aliases[opposite], unique)
                    )
        # Check multiplicity along the whole selected route, not just the first hop.
        for aggregate in select.find_all(exp.Sum, exp.Avg, exp.Count):
            if aggregate.find_ancestor(exp.Select) is not select:
                continue
            if aggregate.find_ancestor(exp.Window) is not None:
                continue
            if isinstance(aggregate.this, exp.Distinct):
                continue
            if isinstance(aggregate, exp.Count):
                # A direct entity-key count retains the source entity's grain.
                # DISTINCT removes join replication. COUNT(*)/COUNT(1) explicitly
                # count joined rows, and custom expressions have no provable
                # entity identity here; do not guess their business meaning.
                column = aggregate.this
                if not isinstance(column, exp.Column):
                    continue
                resolved = origin(scope, column)
                if resolved is None:
                    continue
                parent, physical = resolved
                primary_columns = {
                    column_key(
                        parse_expression(bindings.fields[parent, key], catalog.dialect),
                        catalog.dialect,
                    )
                    for key in catalog.datasets[parent].primary_key
                }
                if physical not in primary_columns:
                    continue
            for alias in {c.table for c in aggregate.find_all(exp.Column)}:
                pending, visited = [alias], set()
                while pending:
                    current = pending.pop()
                    visited.add(current)
                    for other, unique in transitions.get(current, []):
                        if other in visited:
                            continue
                        if not unique:
                            raise SQLValidationError(
                                "Aggregate can fan out across a join whose opposite keys are not declared unique. Aggregate at the required grain before joining, or use the appropriate line-level metric.",
                                code="fanout_risk",
                                details={
                                    "aggregate_alias": alias,
                                    "opposite_alias": other,
                                },
                                repair="Choose the canonical line-level metric or preaggregate the population at its business grain before joining. Unknown key uniqueness is not permission to sum duplicated rows.",
                            )
                        pending.append(other)
        if any(
            not unique for neighbors in transitions.values() for _, unique in neighbors
        ):
            warnings.add(
                "Join uniqueness is established from declared keys or grouping; verify output grain."
            )
        if scope.is_correlated_subquery:
            where = select.args.get("where")
            predicate = where.this if where else None
            pairs, covered = {}, set()
            for condition in _conjuncts(predicate):
                if not isinstance(condition, exp.EQ):
                    continue
                a, b = condition.this, condition.expression
                if not isinstance(a, exp.Column) or not isinstance(b, exp.Column):
                    continue
                external = {c.table for c in scope.external_columns}
                if (a.table in external) == (b.table in external):
                    continue
                resolved = origin(scope, a), origin(scope, b)
                if all(resolved):
                    pairs.setdefault((a.table, b.table), set()).add(resolved)
            matched = match_pairs(pairs)
            for aliases, relation, reverse in matched:
                used.add(relation.name)
                for col in scope.external_columns:
                    if col.table in aliases:
                        covered.add(col.sql())
            if not matched or any(
                col.sql() not in covered for col in scope.external_columns
            ):
                raise SQLValidationError(
                    "Correlated subquery must use declared equality relationship keys in WHERE; rewrite unsupported correlations as explicit declared joins."
                )
        # IN subqueries are semi-joins too; do not allow them to bypass grounding.
        for predicate in select.find_all(exp.In):
            if predicate.find_ancestor(
                exp.Select
            ) is not select or not predicate.args.get("query"):
                continue
            inner = predicate.args["query"].this
            inner_scope = next((s for s in scopes if s.expression is inner), None)
            if (
                not inner_scope
                or len(inner.selects) != 1
                or not isinstance(predicate.this, exp.Column)
            ):
                raise SQLValidationError(
                    "Use EXISTS with declared equality keys for this subquery filter."
                )
            projection = inner.selects[0]
            projection = (
                projection.this if isinstance(projection, exp.Alias) else projection
            )
            if not isinstance(projection, exp.Column):
                raise SQLValidationError(
                    "Subquery membership must select a declared relationship key."
                )
            a, b = origin(scope, predicate.this), origin(inner_scope, projection)
            matched = match_pairs({("outer", "inner"): {(a, b)}}) if a and b else []
            if not matched:
                raise SQLValidationError(
                    "Subquery membership is not grounded in declared relationship keys."
                )
            used.update(relation.name for _, relation, _ in matched)
    active, pending = set(), [scopes[-1]] if scopes else []
    while pending:
        scope = pending.pop()
        if scope in active:
            continue
        active.add(scope)
        pending.extend(
            s for _, s in scope.selected_sources.values() if isinstance(s, Scope)
        )
        pending.extend(scope.subquery_scopes)
        pending.extend(scope.union_scopes)
    for name in metrics:
        expected = normalized(
            parse_expression(bindings.metrics[name].expression, catalog.dialect)
        )
        found = any(
            normalized(node, scope) == expected
            for scope in active
            for node in scope.expression.walk()
            if node.find_ancestor(exp.Select) is scope.expression
            or node is scope.expression
        )
        if not found:
            raise SQLValidationError(
                f"Selected metric {name!r} does not match its canonical expression. Retrieve its definition and preserve its aggregation and filters.",
                code="metric_mismatch",
                details={"metric": name},
                repair="Retrieve this metric's exact expression and preserve its filters, aggregation and operands.",
            )

    def output_expression(scope, node, seen=frozenset()):
        node = node.this if isinstance(node, exp.Alias) else node
        if isinstance(node, exp.Column):
            key = (id(scope), node.table, node.name)
            source = scope.sources.get(node.table)
            if (
                key not in seen
                and isinstance(source, Scope)
                and isinstance(source.expression, exp.Select)
            ):
                for item in source.expression.selects:
                    if item.alias_or_name.casefold() == column_key(
                        node, catalog.dialect
                    ):
                        return output_expression(source, item, seen | {key})
        return normalized(node, scope)

    # Persist only exact output bindings; expressions modified by arithmetic,
    # windows or opaque saved-data transformations are not claimed as canonical.
    # Auto-detect canonical metrics in the final projection even when metric_names
    # was omitted, while still validating any explicitly named metrics above.
    metric_columns = {}
    inferred_metrics = list(metrics)
    candidate_metrics = metrics if metrics else list(catalog.metrics)
    if scopes and isinstance(scopes[-1].expression, exp.Select):
        expected_by_metric = {
            name: normalized(
                parse_expression(bindings.metrics[name].expression, catalog.dialect)
            )
            for name in candidate_metrics
        }
        for projection in scopes[-1].expression.selects:
            actual = output_expression(scopes[-1], projection)
            if actual is None:
                continue
            for name, expected in expected_by_metric.items():
                if expected is not None and actual == expected:
                    metric_columns[projection.alias_or_name.casefold()] = name
                    if name not in inferred_metrics:
                        inferred_metrics.append(name)
                    break
    return {
        "metric_names": inferred_metrics,
        "metric_columns": metric_columns,
        "relationship_names": sorted(used),
        "warnings": sorted(warnings),
        "selected_entities": sorted(
            {"metric:" + name for name in inferred_metrics}
            | {"relationship:" + name for name in used}
            | {
                "field:" + parent + "." + field
                for scope in active
                for column in scope.columns
                if (resolved := origin(scope, column))
                for parent, physical in [resolved]
                for field in catalog.datasets[parent].fields
                if isinstance(
                    (
                        node := parse_expression(
                            bindings.fields[parent, field], catalog.dialect
                        )
                    ),
                    exp.Column,
                )
                and column_key(node, catalog.dialect) == physical
            }
        ),
    }
