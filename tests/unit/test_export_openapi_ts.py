"""OpenAPI 零依赖 TypeScript 类型生成器单元测试。"""

# ruff: noqa: RUF002

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from scripts.export_openapi_ts import generate_ts_from_spec, main

ROOT = Path(__file__).resolve().parents[2]
SPEC_PATH = ROOT / "docs" / "design" / "08" / "openapi-draft.yaml"
GENERATED_TS_PATH = ROOT / "frontend" / "src" / "types" / "openapi.generated.ts"


def _load_spec() -> dict[str, object]:
    loaded = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise AssertionError("openapi-draft.yaml 顶层必须为字典")
    return loaded


def test_generate_ts_is_deterministic() -> None:
    """连续两次生成同一份 OpenAPI 规范必须产出字节级完全一致的字符串。"""
    first = generate_ts_from_spec(SPEC_PATH)
    second = generate_ts_from_spec(SPEC_PATH)
    assert first == second
    assert len(first) > 0


def test_generated_ts_contains_money_and_currency() -> None:
    """生成结果必须包含标准 Money 接口与 CurrencyCode 联合类型。"""
    output = generate_ts_from_spec(SPEC_PATH)
    assert "export type CurrencyCode =" in output
    money_match = re.search(
        r"export interface Money\s*\{(?P<body>[^}]*)\}",
        output,
        flags=re.MULTILINE,
    )
    assert money_match is not None, "缺少 export interface Money 定义"
    body = money_match.group("body")
    assert "amountMinor: number" in body
    assert "currency: CurrencyCode" in body


def test_generated_ts_contains_all_error_codes() -> None:
    """ErrorCode 联合类型必须覆盖规范中的全部枚举值。"""
    spec = _load_spec()
    components = spec["components"]
    assert isinstance(components, dict)
    schemas = components["schemas"]
    assert isinstance(schemas, dict)
    error_code_schema = schemas["ErrorCode"]
    assert isinstance(error_code_schema, dict)
    enum_values = error_code_schema["enum"]
    assert isinstance(enum_values, list)

    output = generate_ts_from_spec(SPEC_PATH)
    block_match = re.search(
        r"export type ErrorCode =\s*(?P<body>(?:\s*\|\s*'[^']+'\n?)+)",
        output,
    )
    assert block_match is not None, "缺少 export type ErrorCode 定义"
    block = block_match.group("body")
    for code in enum_values:
        assert f"'{code}'" in block


def test_generated_ts_contains_all_named_schemas_and_operation_map() -> None:
    """生成结果必须包含全部具名 Schema 以及 OpenApiOperationMap。"""
    spec = _load_spec()
    components = spec["components"]
    assert isinstance(components, dict)
    schemas = components["schemas"]
    assert isinstance(schemas, dict)

    output = generate_ts_from_spec(SPEC_PATH)
    for schema_name in schemas:
        has_interface = f"export interface {schema_name} " in output
        has_type = f"export type {schema_name} =" in output
        has_alias_export = f"as {schema_name} }}" in output
        assert has_interface or has_type or has_alias_export, f"缺少具名 Schema 导出: {schema_name}"

    for key_schema in ("Me", "LoginInput", "ReportCreateInput", "Page"):
        assert (
            f"export interface {key_schema} " in output or f"export type {key_schema} =" in output
        )

    assert "export interface OpenApiOperationMap" in output
    assert "apiHealth:" in output
    assert "postAuthLogin:" in output


def test_generated_ts_forbids_any_and_uses_unknown() -> None:
    """生成代码严禁出现 any，开放对象统一生成 Record<string, unknown>。"""
    output = generate_ts_from_spec(SPEC_PATH)
    forbidden_patterns = (
        r":\s*any\b",
        r"\bany\[\]",
        r"Record<string,\s*any>",
        r"\bas\s+any\b",
    )
    for pattern in forbidden_patterns:
        assert re.search(pattern, output) is None, f"检测到禁止的类型模式: {pattern}"
    assert "Record<string, unknown>" in output


def test_schema_features_coverage(tmp_path: Path) -> None:
    """验证 OpenAPI 3.1.0 的复合类型、可空数组类型、oneOf/allOf/anyOf 及非标识符字段加引号。"""
    sample_spec = {
        "openapi": "3.1.0",
        "info": {"title": "Sample", "version": "1.0.0"},
        "paths": {
            "/api/v1/items/{itemId}": {
                "post": {
                    "operationId": "createSampleItem",
                    "parameters": [
                        {
                            "name": "itemId",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "dry-run",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "boolean"},
                        },
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/CompositeInput"},
                            },
                        },
                    },
                    "responses": {
                        "200": {
                            "description": "OK",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/BaseItem"},
                                },
                            },
                        },
                    },
                },
            },
        },
        "components": {
            "schemas": {
                "BaseItem": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "nullableNote": {"type": ["string", "null"]},
                        "x-trace-id": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "extra": {"type": "object", "additionalProperties": True},
                    },
                    "required": ["id"],
                },
                "UnionChoice": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {"kind": {"enum": ["a"]}},
                            "required": ["kind"],
                        },
                        {
                            "type": "object",
                            "properties": {"kind": {"enum": ["b"]}},
                            "required": ["kind"],
                        },
                    ],
                },
                "AnyChoice": {
                    "anyOf": [
                        {"type": "string"},
                        {"type": "integer"},
                    ],
                },
                "CompositeInput": {
                    "allOf": [
                        {"$ref": "#/components/schemas/BaseItem"},
                        {
                            "type": "object",
                            "properties": {
                                "choice": {"$ref": "#/components/schemas/UnionChoice"},
                                "meta": {"$ref": "#/components/schemas/AnyChoice"},
                            },
                            "required": ["choice"],
                        },
                    ],
                },
            },
        },
    }
    spec_file = tmp_path / "sample.yaml"
    spec_file.write_text(yaml.safe_dump(sample_spec, sort_keys=False), encoding="utf-8")

    output = generate_ts_from_spec(spec_file)
    assert "export interface BaseItem {" in output
    assert "nullableNote?: string | null" in output
    assert "'x-trace-id'?: string" in output
    assert "tags?: string[]" in output
    assert "extra?: Record<string, unknown>" in output
    assert "export type UnionChoice =" in output
    assert "export type AnyChoice = string | number" in output
    assert "export type CompositeInput = BaseItem & {" in output
    assert "'dry-run'?: boolean" in output
    assert "createSampleItem:" in output


def test_committed_file_matches_generator_and_cli_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """已提交的 openapi.generated.ts 必须与生成器输出一致，且 --check 校验通过。"""
    assert GENERATED_TS_PATH.exists(), "缺少已生成的 openapi.generated.ts 文件"
    expected = generate_ts_from_spec(SPEC_PATH)
    actual = GENERATED_TS_PATH.read_text(encoding="utf-8")
    assert actual == expected

    exit_ok = main(["--spec", str(SPEC_PATH), "--out", str(GENERATED_TS_PATH), "--check"])
    assert exit_ok == 0

    stale_file = tmp_path / "stale.ts"
    stale_file.write_text("// stale\n", encoding="utf-8")
    exit_stale = main(["--spec", str(SPEC_PATH), "--out", str(stale_file), "--check"])
    captured = capsys.readouterr()
    assert exit_stale != 0
    assert len(captured.out + captured.err) > 0

    missing_file = tmp_path / "missing.ts"
    exit_missing = main(["--spec", str(SPEC_PATH), "--out", str(missing_file), "--check"])
    assert exit_missing != 0
