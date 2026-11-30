"""OData $filter, $orderby, and $select parser for SQLAlchemy.

Translates OData query strings into SQLAlchemy clause elements.  Designed as
a standalone, reusable utility — it has no assumptions about the domain model
and works with any SQLAlchemy ``DeclarativeBase`` subclass.

─────────────────────────────────────────────────────────────────────────────
Public API
─────────────────────────────────────────────────────────────────────────────
  parse_filter(raw, model, allows)          → ParsedFilter
  parse_orderby(raw, model, allows)         → list of order clauses | None
  parse_select(raw, selectable)             → ParsedSelect

─────────────────────────────────────────────────────────────────────────────
Return types
─────────────────────────────────────────────────────────────────────────────
  ParsedFilter(clause, joins)
    clause  — SQLAlchemy boolean clause or None
    joins   — reserved for future JOIN-based filter optimisations; currently
              always an empty set (filter nav paths use correlated EXISTS)

  ParsedSelect(scalars, relations)
    scalars   — set of root scalar field names the caller asked for. NÃO vira
                load_only: adiar coluna custa 1 SELECT por coluna, por linha
                (o response_model acessa todas). Ver app/core/loading.py.
    relations — set of relation names to outerjoin + contains_eager

─────────────────────────────────────────────────────────────────────────────
Supported $filter syntax
─────────────────────────────────────────────────────────────────────────────
Scalar comparisons:
  field eq 'value'                    → column == value
  field ne 'value'                    → column != value
  field gt 'value'                    → column > value
  field ge 'value'                    → column >= value
  field lt 'value'                    → column < value
  field le 'value'                    → column <= value

String functions:
  contains(field, 'value')            → column.ilike('%value%')
  startswith(field, 'value')          → column.ilike('value%')

Set membership:
  field in ('a','b','c')              → column.in_([...])

Logical composition:
  cond1 and cond2                     → and_(cond1, cond2)
  (group1) or (group2)                → or_(group1, group2)

Navigation (dot notation) — works for $filter and $orderby:
  relation.field eq 'value'

  All nav filter conditions use correlated EXISTS subqueries regardless of
  cardinality (safe for pagination, no aliasing issues):
    • uselist=False (M:1 or 1:1-unique): rel_attr.has(condition)
    • uselist=True (1:M):                rel_attr.any(condition)

ARRAY columns (e.g. ``Column(ARRAY(String))``):
  eq / ne / contains / in  → PostgreSQL ANY() semantics

─────────────────────────────────────────────────────────────────────────────
Supported $orderby syntax
─────────────────────────────────────────────────────────────────────────────
  field asc, field2 desc              → direct column ordering
  relation.field asc                  → correlated scalar subquery
  relation.count asc                  → correlated COUNT(*) subquery
                                        (useful for ordering by 1:M / M:N size)

─────────────────────────────────────────────────────────────────────────────
Supported $select syntax
─────────────────────────────────────────────────────────────────────────────
  select=field1,field2                → root scalar fields only
  select=relation.field               → triggers LEFT JOIN on that relation
  select=*                            → all root scalars, no relations
  select=field1,relation.field        → mix of scalars and nav paths

  selectable is a set[str] of allowed token strings.  The kind is inferred
  from the token itself: if it contains a dot it is a nav path (relation.field)
  that triggers a LEFT JOIN; otherwise it is a plain root scalar column name.

  The service layer applies outerjoin + contains_eager for each relation in
  ParsedSelect.relations (e noload nas demais). ParsedSelect.scalars NÃO
  restringe colunas — ver a nota em app/core/loading.py.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import (
    ARRAY,
    Boolean,
    Date,
    DateTime,
    Float,
    Integer,
    Numeric,
    and_,
    func,
    or_,
    select,
)
from sqlalchemy.orm import DeclarativeBase, RelationshipProperty

# ─── Result dataclasses ───────────────────────────────────────────────────────


@dataclass
class ParsedFilter:
    """Result of parse_filter.

    clause — SQLAlchemy boolean clause, or None when no $filter was given.
    joins  — relation names that must be LEFT JOIN'd before the WHERE clause
             is applied (populated only for uselist=False nav paths).
    """

    clause: Any | None = None
    joins: set[str] = field(default_factory=set)


@dataclass
class ParsedSelect:
    """Result of parse_select.

    scalars   — root scalar field names the caller asked for. Informativo: as
                colunas NÃO são restringidas (adiar coluna custa 1 SELECT por
                coluna, por linha — ver app/core/loading.py).
    relations — relation names to eager-load via outerjoin + contains_eager.
    """

    scalars: set[str] = field(default_factory=set)
    relations: set[str] = field(default_factory=set)


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _escape_like(value: str) -> str:
    """Escape LIKE special characters so user input is treated literally."""
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _get_column(model: type[DeclarativeBase], field: str, allows: set[str]):
    """Return a column object after validating the field name."""
    if field not in allows:
        raise HTTPException(status_code=400, detail=f'Field not allowed in query: {field}')
    col = getattr(model, field, None)
    if col is None:
        raise HTTPException(status_code=400, detail=f'Unknown field: {field}')
    return col


def _is_array_column(col) -> bool:
    """Check whether a mapped column is an ARRAY type."""
    try:
        return isinstance(col.property.columns[0].type, ARRAY)
    except (AttributeError, IndexError):
        return False


def _coerce(col, value: str):
    """Converte o literal do $filter para o tipo da COLUNA.

    O OData chega sempre como texto (`instant ge '2026-07-01'`), e o psycopg liga
    o parâmetro como VARCHAR. O Postgres não compara `date >= varchar` nem
    `double precision > varchar` — o filtro estourava 500 em QUALQUER coluna que
    não fosse texto. Ficou escondido porque só filtrávamos strings (referência,
    identificador) até o extrato bancário aparecer com filtro por data.

    Valor que não converte volta como texto: quem erra a sintaxe merece o erro do
    banco, não um filtro silenciosamente ignorado.
    """
    try:
        column_type = col.property.columns[0].type
    except (AttributeError, IndexError):
        return value
    try:
        if isinstance(column_type, DateTime):
            return datetime.fromisoformat(value)
        if isinstance(column_type, Date):
            return date.fromisoformat(value[:10])
        if isinstance(column_type, Boolean):
            return value.strip().lower() in ('true', '1', 't', 'yes')
        if isinstance(column_type, Integer):
            return int(value)
        if isinstance(column_type, (Float, Numeric)):
            return float(value)
    except (TypeError, ValueError):
        return value
    return value


def _resolve_navigation(model: type[DeclarativeBase], nav_path: str, allows: set[str]):
    """Resolve a dot-notation navigation path into its constituent parts.

    Returns ``(rel_name, rel_attr, target_model, field, uselist)``.

    Examples of *nav_path*: ``"installation.status"``, ``"charges.count"``.
    The full *nav_path* must be present in *allows*; the relationship must
    exist on *model* and must be a proper ``RelationshipProperty``.
    """
    if nav_path not in allows:
        raise HTTPException(status_code=400, detail=f'Field not allowed in query: {nav_path}')

    rel_name, field = nav_path.split('.', 1)
    rel_attr = getattr(model, rel_name, None)
    if rel_attr is None:
        raise HTTPException(status_code=400, detail=f'Unknown relationship: {rel_name}')

    prop = rel_attr.property
    if not isinstance(prop, RelationshipProperty):
        raise HTTPException(status_code=400, detail=f'Not a relationship: {rel_name}')

    target_model = prop.mapper.class_
    uselist = prop.uselist

    return rel_name, rel_attr, target_model, field, uselist


# ─── $filter parser ─────────────────────────────────────────────────────────

_COMPARISON_OPS = {'eq', 'ne', 'gt', 'ge', 'lt', 'le'}

# Matches: field op 'value'  (field may include one dot: relation.field)
_RE_COMPARISON = re.compile(r"(\w+(?:\.\w+)?)\s+(eq|ne|gt|ge|lt|le)\s+'((?:[^'\\]|\\.)*)'")

# Matches: contains(field, 'value') or startswith(field, 'value')
_RE_FUNCTION = re.compile(r"(contains|startswith)\((\w+(?:\.\w+)?),\s*'((?:[^'\\]|\\.)*)'\)")

# Matches: field in ('a','b','c')
_RE_IN = re.compile(r'(\w+(?:\.\w+)?)\s+in\s+\(([^)]+)\)')

# Extracts individual quoted values from an IN list
_RE_IN_VALUES = re.compile(r"'((?:[^'\\]|\\.)*)'")


def _navigation_clause(rel_attr, target_model, rel_field: str, uselist: bool, make_col_clause):
    """Build a correlated EXISTS clause for a navigation filter condition.

    Uses rel_attr.has() for uselist=False (M:1 / 1:1-unique) and
    rel_attr.any() for uselist=True (1:M).  Both strategies produce a safe
    correlated subquery in the WHERE clause without requiring an explicit JOIN,
    which avoids aliasing conflicts when two relations share the same target
    table (e.g. Share.producer and Share.consumer both join Installation).
    """
    target_col = getattr(target_model, rel_field, None)
    if target_col is None:
        raise HTTPException(status_code=400, detail=f'Unknown field on related model: {rel_field}')
    inner = make_col_clause(target_col)
    if uselist:
        return rel_attr.any(inner)
    return rel_attr.has(inner)


def _parse_single_condition(token: str, model, allows: set[str]):
    """Parse one atomic condition and return a SQLAlchemy clause.

    Navigation paths (dot notation) produce correlated EXISTS subqueries
    regardless of cardinality — no JOIN is added to the main query.
    """
    token = token.strip()

    # Function: contains(field, 'val') / startswith(field, 'val')
    m = _RE_FUNCTION.fullmatch(token)
    if m:
        func_name, field, value = m.group(1), m.group(2), m.group(3)
        escaped = _escape_like(value)
        pattern = f'%{escaped}%' if func_name == 'contains' else f'{escaped}%'
        if '.' in field:
            _rel_name, rel_attr, target_model, rel_field, uselist = _resolve_navigation(
                model, field, allows
            )
            return _navigation_clause(
                rel_attr, target_model, rel_field, uselist, lambda col: col.ilike(pattern)
            )
        col = _get_column(model, field, allows)
        if _is_array_column(col):
            return col.any(value)
        return col.ilike(pattern)

    # IN: field in ('a','b','c')
    m = _RE_IN.fullmatch(token)
    if m:
        field = m.group(1)
        values = _RE_IN_VALUES.findall(m.group(2))
        if '.' in field:
            _rel_name, rel_attr, target_model, rel_field, uselist = _resolve_navigation(
                model, field, allows
            )
            return _navigation_clause(
                rel_attr, target_model, rel_field, uselist, lambda col: col.in_(values)
            )
        col = _get_column(model, field, allows)
        if _is_array_column(col):
            return or_(*[col.any(v) for v in values])
        return col.in_([_coerce(col, v) for v in values])

    # Comparison: field op 'value'
    m = _RE_COMPARISON.fullmatch(token)
    if m:
        field, op, value = m.group(1), m.group(2), m.group(3)
        if '.' in field:
            _rel_name, rel_attr, target_model, rel_field, uselist = _resolve_navigation(
                model, field, allows
            )
            _OP_MAP = {
                'eq': lambda col: col.__eq__(_coerce(col, value)),
                'ne': lambda col: col.__ne__(_coerce(col, value)),
                'gt': lambda col: col.__gt__(_coerce(col, value)),
                'ge': lambda col: col.__ge__(_coerce(col, value)),
                'lt': lambda col: col.__lt__(_coerce(col, value)),
                'le': lambda col: col.__le__(_coerce(col, value)),
            }
            return _navigation_clause(rel_attr, target_model, rel_field, uselist, _OP_MAP[op])
        col = _get_column(model, field, allows)
        if _is_array_column(col):
            if op == 'eq':
                return col.any(value)
            if op == 'ne':
                return ~col.any(value)
        ops = {
            'eq': col.__eq__,
            'ne': col.__ne__,
            'gt': col.__gt__,
            'ge': col.__ge__,
            'lt': col.__lt__,
            'le': col.__le__,
        }
        return ops[op](_coerce(col, value))

    # `or` solto é o engano mais comum e o mais difícil de diagnosticar pela mensagem
    # genérica: a gramática aceita OR apenas ENTRE grupos parentizados. Dizer isso aqui
    # poupa quem chamou de ir ler o parser. (No frontend, use `orOfAnds`.)
    if re.search(r'\bor\b', token, re.IGNORECASE):
        raise HTTPException(
            status_code=400,
            detail=(
                'Invalid filter condition: `or` só é aceito ENTRE grupos '
                'parentizados — use (a and b) or (c and d), repetindo as '
                f'condições AND em cada grupo. Recebido: {token}'
            ),
        )
    raise HTTPException(status_code=400, detail=f'Invalid filter condition: {token}')


def _parse_and_group(group: str, model, allows: set[str]):
    """Parse conditions joined by `` and `` within a single group."""
    parts = re.split(r'\s+and\s+', group.strip())
    clauses = [_parse_single_condition(p, model, allows) for p in parts]
    return and_(*clauses) if len(clauses) > 1 else clauses[0]


def parse_filter(raw: str | None, model, allows: set[str]) -> ParsedFilter:
    """Parse an OData $filter string into a ParsedFilter.

    ParsedFilter.clause is None when *raw* is empty/None.
    ParsedFilter.joins is always empty — nav paths use correlated EXISTS so
    no explicit JOIN is needed in the main query.
    """
    if not raw or not raw.strip():
        return ParsedFilter()

    raw = raw.strip()

    # Check for OR-of-ANDs: (group1) or (group2) ...
    # Each group is wrapped in parentheses.
    if raw.startswith('('):
        groups: list[str] = []
        depth = 0
        start = 0
        for i, ch in enumerate(raw):
            if ch == '(':
                if depth == 0:
                    start = i + 1
                depth += 1
            elif ch == ')':
                depth -= 1
                if depth == 0:
                    groups.append(raw[start:i])
        if groups:
            clauses = [_parse_and_group(g, model, allows) for g in groups]
            clause = or_(*clauses) if len(clauses) > 1 else clauses[0]
            return ParsedFilter(clause=clause)

    # Single group (no outer parens): just AND conditions
    clause = _parse_and_group(raw, model, allows)
    return ParsedFilter(clause=clause)


# ─── $orderby parser ────────────────────────────────────────────────────────

# Matches: field [asc|desc]  (field may include one dot: relation.field)
_RE_ORDER_ITEM = re.compile(r'(\w+(?:\.\w+)?)(?:\s+(asc|desc))?')


def parse_orderby(raw: str | None, model, allows: set[str]):
    """Parse an OData $orderby string into a list of SQLAlchemy order clauses.

    Nav-path fields (e.g. ``installation.name``) produce a correlated scalar
    subquery.  The special suffix ``.count`` on a one-to-many relationship
    produces a correlated COUNT(*) subquery.

    Returns ``None`` when *raw* is empty/None.
    """
    if not raw or not raw.strip():
        return None

    items = [s.strip() for s in raw.split(',') if s.strip()]
    clauses = []
    for item in items:
        m = _RE_ORDER_ITEM.fullmatch(item)
        if not m:
            raise HTTPException(status_code=400, detail=f'Invalid orderby expression: {item}')
        field = m.group(1)
        direction = m.group(2) or 'asc'

        if '.' in field:
            rel_name, rel_attr, target_model, rel_field, uselist = _resolve_navigation(
                model, field, allows
            )
            prop: RelationshipProperty = rel_attr.property

            if rel_field == 'count':
                # Correlated COUNT(*) subquery for one-to-many relationships
                fk_pairs = list(prop.synchronize_pairs)
                if not fk_pairs:
                    raise HTTPException(
                        status_code=400, detail=f'Cannot order by count on {field}: no FK found'
                    )
                local_col, remote_col = fk_pairs[0]
                subq = (
                    select(func.count())
                    .where(remote_col == local_col)
                    .correlate(model)
                    .scalar_subquery()
                )
            else:
                # Correlated scalar subquery for a specific field on a related model
                target_col = getattr(target_model, rel_field, None)
                if target_col is None:
                    raise HTTPException(
                        status_code=400, detail=f'Unknown field on related model: {rel_field}'
                    )
                fk_pairs = list(prop.synchronize_pairs)
                local_col, remote_col = fk_pairs[0]
                subq = (
                    select(target_col)
                    .where(remote_col == local_col)
                    .correlate(model)
                    .scalar_subquery()
                )

            clauses.append(subq.asc() if direction == 'asc' else subq.desc())
        else:
            col = _get_column(model, field, allows)
            clauses.append(col.asc() if direction == 'asc' else col.desc())
    return clauses


# ─── $select parser ─────────────────────────────────────────────────────────


def parse_select(raw: str | None, selectable: set[str]) -> ParsedSelect:
    """Parse an OData $select string into a ParsedSelect.

    *selectable* is the set of allowed token strings.  The kind of each token
    is inferred from its value:
      dot-notation (e.g. ``'payment.effective'``) → nav relation path.
      plain name   (e.g. ``'reference'``)         → root scalar column.

    Returns ParsedSelect with empty sets when *raw* is None, empty, or ``"*"``
    (meaning "all root scalars, no relations").  Raises HTTP 400 for any token
    not present in *selectable*.
    """
    if not raw or not raw.strip() or raw.strip() == '*':
        return ParsedSelect()

    scalars: set[str] = set()
    relations: set[str] = set()

    for token in (t.strip() for t in raw.split(',') if t.strip()):
        if token not in selectable:
            raise HTTPException(status_code=400, detail=f'Select field not allowed: {token}')
        if '.' in token:
            rel_name = token.split('.', 1)[0]
            relations.add(rel_name)
        else:
            scalars.add(token)

    return ParsedSelect(scalars=scalars, relations=relations)
