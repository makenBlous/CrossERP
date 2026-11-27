"""仓库数据范围解析单元测试: 全量、自有、指定列表、未实现维度拒绝与收窄."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy import Column, MetaData, Table, Uuid, select
from sqlalchemy.dialects import sqlite

from crosserp.api.errors import APIError, ErrorCode
from crosserp.iam.scope import (
    ALL_WAREHOUSES,
    AllWarehouses,
    apply_warehouse_scope,
    assert_no_unimplemented_scope,
    choose_warehouse_entity_rules,
    resolve_warehouse_scope,
    warehouse_contains,
)


def _ids(count: int) -> list[UUID]:
    return [uuid4() for _ in range(count)]


def _compile_sql(statement: object) -> str:
    return str(statement.compile(dialect=sqlite.dialect()))  # type: ignore[attr-defined]


def test_all_token_and_rule_resolve_to_all_warehouses() -> None:
    first, second = _ids(2)
    by_token = resolve_warehouse_scope(
        {"all"},
        role_rules=[],
        global_rules=[],
        assigned_warehouse_ids=frozenset({first}),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=False,
        agent_warehouse_ids=frozenset(),
        universe_warehouse_ids=frozenset({first, second}),
    )
    by_rule = resolve_warehouse_scope(
        set(),
        role_rules=[("all", [])],
        global_rules=[],
        assigned_warehouse_ids=frozenset(),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=False,
        agent_warehouse_ids=frozenset(),
        universe_warehouse_ids=frozenset({first, second}),
    )

    assert by_token == ALL_WAREHOUSES
    assert isinstance(by_token, AllWarehouses)
    assert by_rule == ALL_WAREHOUSES


def test_warehouse_and_owned_warehouses_resolve_to_assigned_ids() -> None:
    assigned, other = _ids(2)
    by_warehouse = resolve_warehouse_scope(
        {"warehouse"},
        role_rules=[],
        global_rules=[],
        assigned_warehouse_ids=frozenset({assigned}),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=False,
        agent_warehouse_ids=frozenset(),
        universe_warehouse_ids=frozenset({assigned, other}),
    )
    by_owned = resolve_warehouse_scope(
        {"ownedWarehouses"},
        role_rules=[],
        global_rules=[],
        assigned_warehouse_ids=frozenset({assigned}),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=False,
        agent_warehouse_ids=frozenset(),
        universe_warehouse_ids=frozenset({assigned, other}),
    )
    empty_assigned = resolve_warehouse_scope(
        {"warehouse"},
        role_rules=[],
        global_rules=[],
        assigned_warehouse_ids=frozenset(),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=False,
        agent_warehouse_ids=frozenset(),
        universe_warehouse_ids=frozenset({assigned, other}),
    )

    assert by_warehouse == frozenset({assigned})
    assert by_owned == frozenset({assigned})
    assert empty_assigned == frozenset()


def test_warehouse_ids_rule_parses_uuids_and_rejects_malformed_uuid_with_403() -> None:
    first, second = _ids(2)
    scope = resolve_warehouse_scope(
        set(),
        role_rules=[("warehouseIds", [str(first)]), ("warehouseIds", [str(second)])],
        global_rules=[],
        assigned_warehouse_ids=frozenset(),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=False,
        agent_warehouse_ids=frozenset(),
        universe_warehouse_ids=frozenset({first, second}),
    )
    assert scope == frozenset({first, second})

    with pytest.raises(APIError) as bad_uuid:
        resolve_warehouse_scope(
            {"warehouse"},
            role_rules=[],
            global_rules=[("warehouseIds", ["not-a-uuid"])],
            assigned_warehouse_ids=frozenset({first}),
            allow_tokens=set(),
            deny_tokens=set(),
            apply_agent_narrowing=False,
            agent_warehouse_ids=frozenset(),
            universe_warehouse_ids=frozenset({first}),
        )
    assert bad_uuid.value.code is ErrorCode.DATA_SCOPE_DENIED
    assert bad_uuid.value.status_code == 403


def test_no_rules_returns_empty_frozenset_not_all_warehouses() -> None:
    wh = uuid4()
    no_rules = resolve_warehouse_scope(
        set(),
        role_rules=[],
        global_rules=[],
        assigned_warehouse_ids=frozenset({wh}),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=False,
        agent_warehouse_ids=frozenset(),
        universe_warehouse_ids=frozenset({wh}),
    )
    store_only = resolve_warehouse_scope(
        {"ownedStores"},
        role_rules=[],
        global_rules=[],
        assigned_warehouse_ids=frozenset({wh}),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=False,
        agent_warehouse_ids=frozenset(),
        universe_warehouse_ids=frozenset({wh}),
    )

    assert no_rules == frozenset()
    assert not isinstance(no_rules, AllWarehouses)
    assert store_only == frozenset()


def test_unimplemented_scope_dimension_raises_data_scope_denied() -> None:
    with pytest.raises(APIError) as by_token:
        assert_no_unimplemented_scope({"warehouse", "purchaseOrder"})
    assert by_token.value.code is ErrorCode.DATA_SCOPE_DENIED
    assert by_token.value.status_code == 403
    assert by_token.value.details == {
        "rule": "SCOPE_DIMENSION_UNIMPLEMENTED",
        "dimensions": ["purchaseOrder"],
    }

    with pytest.raises(APIError) as by_rule:
        resolve_warehouse_scope(
            {"all"},
            role_rules=[("department", ["ops"])],
            global_rules=[],
            assigned_warehouse_ids=frozenset(),
            allow_tokens=set(),
            deny_tokens=set(),
            apply_agent_narrowing=False,
            agent_warehouse_ids=frozenset(),
            universe_warehouse_ids=frozenset(),
        )
    assert by_rule.value.code is ErrorCode.DATA_SCOPE_DENIED
    assert by_rule.value.status_code == 403
    assert by_rule.value.details == {
        "rule": "SCOPE_DIMENSION_UNIMPLEMENTED",
        "dimensions": ["department"],
    }


def test_multi_source_narrowing_and_agent_intersection() -> None:
    wh1, wh2, wh3 = _ids(3)
    global_narrowed = resolve_warehouse_scope(
        {"all"},
        role_rules=[],
        global_rules=[("warehouseIds", [str(wh1), str(wh2)])],
        assigned_warehouse_ids=frozenset(),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=False,
        agent_warehouse_ids=frozenset(),
        universe_warehouse_ids=frozenset({wh1, wh2, wh3}),
    )
    assert global_narrowed == frozenset({wh1, wh2})

    agent_narrowed = resolve_warehouse_scope(
        {"all"},
        role_rules=[],
        global_rules=[],
        assigned_warehouse_ids=frozenset(),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=True,
        agent_warehouse_ids=frozenset({wh1}),
        universe_warehouse_ids=frozenset({wh1, wh2}),
    )
    assert agent_narrowed == frozenset({wh1})

    agent_cannot_expand = resolve_warehouse_scope(
        {"warehouse"},
        role_rules=[],
        global_rules=[],
        assigned_warehouse_ids=frozenset({wh1}),
        allow_tokens=set(),
        deny_tokens=set(),
        apply_agent_narrowing=True,
        agent_warehouse_ids=frozenset({wh1, wh2}),
        universe_warehouse_ids=frozenset({wh1, wh2}),
    )
    assert agent_cannot_expand == frozenset({wh1})


def test_apply_warehouse_scope_and_warehouse_contains() -> None:
    meta = MetaData()
    tbl = Table("dummy_wh", meta, Column("warehouse_id", Uuid(), primary_key=True))
    base = select(tbl)
    wh1, wh2 = _ids(2)

    all_sql = _compile_sql(apply_warehouse_scope(base, tbl.c.warehouse_id, ALL_WAREHOUSES))
    empty_sql = _compile_sql(apply_warehouse_scope(base, tbl.c.warehouse_id, frozenset()))
    subset_sql = _compile_sql(apply_warehouse_scope(base, tbl.c.warehouse_id, frozenset({wh1})))

    assert "WHERE" not in all_sql
    assert "WHERE 0 = 1" in empty_sql or "WHERE false" in empty_sql.lower()
    assert "warehouse_id IN" in subset_sql

    assert warehouse_contains(ALL_WAREHOUSES, wh1) is True
    assert warehouse_contains(ALL_WAREHOUSES, None) is False
    assert warehouse_contains(frozenset(), wh1) is False
    assert warehouse_contains(frozenset(), None) is False
    assert warehouse_contains(frozenset({wh1}), wh1) is True
    assert warehouse_contains(frozenset({wh1}), wh2) is False


def test_choose_warehouse_entity_rules_prefers_entity_over_wildcard() -> None:
    wh1, wh2 = _ids(2)
    rows = [
        ("*", "warehouseIds", [str(wh1)]),
        ("Warehouse", "warehouseIds", [str(wh2)]),
    ]
    assert choose_warehouse_entity_rules(rows, "Warehouse") == [("warehouseIds", [str(wh2)])]
    assert choose_warehouse_entity_rules(rows, "Shipment") == [("warehouseIds", [str(wh1)])]
