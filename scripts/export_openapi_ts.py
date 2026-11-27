"""从 OpenAPI 3.1.0 YAML 草案零依赖生成前端 TypeScript 契约类型。

用法：
    uv run python scripts/export_openapi_ts.py
    uv run python scripts/export_openapi_ts.py --check
    uv run python scripts/export_openapi_ts.py --spec <yaml路径> --out <ts路径>
"""

# ruff: noqa: RUF001, RUF002

from __future__ import annotations

import argparse
import difflib
import re
import sys
from pathlib import Path
from typing import cast

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SPEC_PATH = ROOT / "docs" / "design" / "08" / "openapi-draft.yaml"
DEFAULT_OUT_PATH = ROOT / "frontend" / "src" / "types" / "openapi.generated.ts"
HTTP_METHODS: tuple[str, ...] = ("get", "post", "put", "patch", "delete")
JS_IDENTIFIER_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")
TS_BUILTIN_GENERIC_NAMES: frozenset[str] = frozenset(
    {
        "Record",
        "Partial",
        "Required",
        "Readonly",
        "Pick",
        "Omit",
        "Exclude",
        "Extract",
        "NonNullable",
        "Parameters",
        "ReturnType",
        "Promise",
        "Array",
        "ReadonlyArray",
        "Map",
        "Set",
    }
)

JsonValue = str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
SchemaDict = dict[str, JsonValue]


def _quote_ts_string(value: str) -> str:
    """将字符串转义为符合前端 ESLint 规范的单引号 TypeScript 字符串字面量。"""
    escaped = (
        value.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r")
    )
    return f"'{escaped}'"


def _format_property_key(name: str) -> str:
    """规范化对象属性名；非 JS 标识符使用单引号包裹。"""
    if JS_IDENTIFIER_RE.match(name):
        return name
    return _quote_ts_string(name)


def _format_literal(value: JsonValue) -> str:
    """将 YAML 中的枚举或常量值转换为 TypeScript 字面量。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, str):
        return _quote_ts_string(value)
    return "unknown"


def _extract_ref_name(ref: str, shadowed_names: set[str] | None = None) -> str:
    """从 #$ref 路径中提取末尾组件名；若与 TS 内置泛型重名则映射到安全内部别名。"""
    name = ref.rsplit("/", 1)[-1]
    if shadowed_names is not None and name in shadowed_names:
        return f"OpenApiSchema{name}"
    return name


def _wrap_for_array(type_expr: str) -> str:
    """当数组元素类型是复合表达式时加括号再拼接 []。"""
    if "|" in type_expr or "&" in type_expr or "\n" in type_expr:
        return f"({type_expr})[]"
    return f"{type_expr}[]"


def _indent_block(text: str, spaces: int) -> str:
    """为多行类型文本的后续行增加缩进。"""
    lines = text.splitlines()
    if len(lines) <= 1:
        return text
    prefix = " " * spaces
    return "\n".join([lines[0], *[f"{prefix}{line}" if line else "" for line in lines[1:]]])


def _primitive_type(type_name: str) -> str:
    """映射 OpenAPI 基础标量类型到 TypeScript 类型。"""
    if type_name == "string":
        return "string"
    if type_name in {"integer", "number"}:
        return "number"
    if type_name == "boolean":
        return "boolean"
    if type_name == "null":
        return "null"
    if type_name == "array":
        return "unknown[]"
    if type_name == "object":
        return "Record<string, unknown>"
    return "unknown"


def _render_object_body(
    schema: SchemaDict,
    indent_level: int,
    shadowed_names: set[str],
) -> str:
    """渲染对象类型的属性体（含大括号）。"""
    indent = " " * (indent_level * 2)
    inner_indent = " " * ((indent_level + 1) * 2)

    props: dict[str, JsonValue] = {}
    if "properties" in schema:
        raw_props = schema["properties"]
        if isinstance(raw_props, dict):
            props = cast(dict[str, JsonValue], raw_props)

    required_set: set[str] = set()
    if "required" in schema:
        raw_required = schema["required"]
        if isinstance(raw_required, list):
            required_set = {item for item in raw_required if isinstance(item, str)}

    lines: list[str] = ["{"]
    for prop_name, prop_schema in props.items():
        if not isinstance(prop_schema, dict):
            continue
        ts_type = _schema_to_ts(prop_schema, indent_level + 1, shadowed_names)
        optional_mark = "" if prop_name in required_set else "?"
        key_expr = _format_property_key(prop_name)
        indented_type = _indent_block(ts_type, 0)
        lines.append(f"{inner_indent}{key_expr}{optional_mark}: {indented_type}")
    lines.append(f"{indent}}}")
    return "\n".join(lines)


def _render_object_type(
    schema: SchemaDict,
    indent_level: int,
    shadowed_names: set[str],
) -> str:
    """将 object Schema 转换为 TypeScript 对象或 Record 类型，严禁使用 any。"""
    has_props = "properties" in schema and isinstance(schema["properties"], dict)
    props_dict = cast(dict[str, JsonValue], schema["properties"]) if has_props else {}

    has_additional = "additionalProperties" in schema
    additional = schema["additionalProperties"] if has_additional else None

    if not props_dict:
        if additional is False:
            return "Record<string, never>"
        if isinstance(additional, dict):
            value_ts = _schema_to_ts(additional, indent_level, shadowed_names)
            return f"Record<string, {value_ts}>"
        return "Record<string, unknown>"

    body = _render_object_body(schema, indent_level, shadowed_names)
    if additional is True:
        return f"{body} & Record<string, unknown>"
    if isinstance(additional, dict):
        value_ts = _schema_to_ts(additional, indent_level, shadowed_names)
        return f"{body} & Record<string, {value_ts}>"
    return body


def _schema_to_ts(
    schema: SchemaDict,
    indent_level: int = 0,
    shadowed_names: set[str] | None = None,
) -> str:
    """递归将 OpenAPI 3.1.0 Schema 节点转换为 TypeScript 类型表达式。"""
    resolved_shadows = shadowed_names if shadowed_names is not None else set()

    if "$ref" in schema and isinstance(schema["$ref"], str):
        return _extract_ref_name(schema["$ref"], resolved_shadows)

    if "const" in schema:
        return _format_literal(schema["const"])

    if "enum" in schema and isinstance(schema["enum"], list):
        literals = [_format_literal(item) for item in schema["enum"]]
        if literals:
            return " | ".join(literals)
        return "never"

    if "allOf" in schema and isinstance(schema["allOf"], list):
        parts = [
            _schema_to_ts(item, indent_level, resolved_shadows)
            for item in schema["allOf"]
            if isinstance(item, dict)
        ]
        return " & ".join(parts) if parts else "unknown"

    for union_key in ("oneOf", "anyOf"):
        if union_key in schema and isinstance(schema[union_key], list):
            parts = [
                _schema_to_ts(item, indent_level, resolved_shadows)
                for item in schema[union_key]
                if isinstance(item, dict)
            ]
            return " | ".join(parts) if parts else "unknown"

    if "type" in schema:
        raw_type = schema["type"]
        if isinstance(raw_type, list):
            mapped: list[str] = []
            for item in raw_type:
                if not isinstance(item, str):
                    continue
                if item == "array":
                    array_schema = dict(schema)
                    array_schema["type"] = "array"
                    mapped.append(_schema_to_ts(array_schema, indent_level, resolved_shadows))
                elif item == "object":
                    obj_schema = dict(schema)
                    obj_schema["type"] = "object"
                    mapped.append(_schema_to_ts(obj_schema, indent_level, resolved_shadows))
                else:
                    mapped.append(_primitive_type(item))
            return " | ".join(mapped) if mapped else "unknown"

        if raw_type == "array":
            if "items" in schema and isinstance(schema["items"], dict):
                item_ts = _schema_to_ts(schema["items"], indent_level, resolved_shadows)
                return _wrap_for_array(item_ts)
            return "unknown[]"

        if raw_type == "object":
            return _render_object_type(schema, indent_level, resolved_shadows)

        if isinstance(raw_type, str):
            return _primitive_type(raw_type)

    if "properties" in schema or "additionalProperties" in schema:
        return _render_object_type(schema, indent_level, resolved_shadows)

    return "unknown"


def _render_named_schema(name: str, schema: SchemaDict, shadowed_names: set[str]) -> str:
    """渲染 components.schemas 中的顶层具名导出声明。"""
    is_shadowed = name in shadowed_names
    decl_name = f"OpenApiSchema{name}" if is_shadowed else name
    export_prefix = "" if is_shadowed else "export "

    is_plain_object = (
        "type" in schema
        and schema["type"] == "object"
        and "properties" in schema
        and isinstance(schema["properties"], dict)
        and len(schema["properties"]) > 0
        and ("additionalProperties" not in schema or schema["additionalProperties"] is False)
        and "$ref" not in schema
        and "allOf" not in schema
        and "oneOf" not in schema
        and "anyOf" not in schema
        and "enum" not in schema
    )
    if is_plain_object:
        body = _render_object_body(schema, 0, shadowed_names)
        decl = f"{export_prefix}interface {decl_name} {body}"
        if is_shadowed:
            return f"{decl}\n\nexport type {{ {decl_name} as {name} }}"
        return decl

    if "enum" in schema and isinstance(schema["enum"], list) and len(schema["enum"]) > 3:
        literals = "\n".join(f"  | {_format_literal(item)}" for item in schema["enum"])
        decl = f"{export_prefix}type {decl_name} =\n{literals}"
        if is_shadowed:
            return f"{decl}\n\nexport type {{ {decl_name} as {name} }}"
        return decl

    for union_key in ("oneOf", "anyOf"):
        if (
            union_key in schema
            and isinstance(schema[union_key], list)
            and len(schema[union_key]) > 2
        ):
            branches = "\n".join(
                f"  | {_schema_to_ts(item, 1, shadowed_names)}"
                for item in schema[union_key]
                if isinstance(item, dict)
            )
            decl = f"{export_prefix}type {decl_name} =\n{branches}"
            if is_shadowed:
                return f"{decl}\n\nexport type {{ {decl_name} as {name} }}"
            return decl

    ts_expr = _schema_to_ts(schema, 0, shadowed_names)
    decl = f"{export_prefix}type {decl_name} = {ts_expr}"
    if is_shadowed:
        return f"{decl}\n\nexport type {{ {decl_name} as {name} }}"
    return decl


def _resolve_parameter(
    param: SchemaDict,
    comp_parameters: dict[str, JsonValue],
) -> SchemaDict | None:
    """解析参数定义，支持引用 #/components/parameters/...。"""
    if "$ref" in param and isinstance(param["$ref"], str):
        ref_name = _extract_ref_name(param["$ref"])
        if ref_name in comp_parameters and isinstance(comp_parameters[ref_name], dict):
            return comp_parameters[ref_name]
        return None
    return param


def _render_param_object(
    params: list[SchemaDict],
    indent_level: int,
    shadowed_names: set[str],
) -> str:
    """将路径或查询参数列表渲染为 TypeScript 对象类型。"""
    if not params:
        return "never"
    indent = " " * (indent_level * 2)
    inner_indent = " " * ((indent_level + 1) * 2)
    lines: list[str] = ["{"]
    seen_names: set[str] = set()
    for param in params:
        if "name" not in param or not isinstance(param["name"], str):
            continue
        name = param["name"]
        if name in seen_names:
            continue
        seen_names.add(name)
        is_required = "required" in param and param["required"] is True
        optional_mark = "" if is_required else "?"
        if "schema" in param and isinstance(param["schema"], dict):
            ts_type = _schema_to_ts(param["schema"], indent_level + 1, shadowed_names)
        else:
            ts_type = "unknown"
        lines.append(f"{inner_indent}{_format_property_key(name)}{optional_mark}: {ts_type}")
    lines.append(f"{indent}}}")
    return "\n".join(lines) if len(lines) > 2 else "never"


def _extract_request_body_type(
    operation: SchemaDict,
    indent_level: int,
    shadowed_names: set[str],
) -> str:
    """提取操作的请求体类型。"""
    if "requestBody" not in operation or not isinstance(operation["requestBody"], dict):
        return "never"
    rb = operation["requestBody"]
    if "content" not in rb or not isinstance(rb["content"], dict):
        return "never"
    content = rb["content"]
    if "application/json" in content and isinstance(content["application/json"], dict):
        media = content["application/json"]
        if "schema" in media and isinstance(media["schema"], dict):
            return _schema_to_ts(media["schema"], indent_level, shadowed_names)
    if "multipart/form-data" in content:
        return "FormData"
    for media in content.values():
        if isinstance(media, dict) and "schema" in media and isinstance(media["schema"], dict):
            return _schema_to_ts(media["schema"], indent_level, shadowed_names)
    return "unknown"


def _extract_response_type(
    operation: SchemaDict,
    indent_level: int,
    shadowed_names: set[str],
) -> str:
    """提取操作 2xx 成功响应的返回类型。"""
    if "responses" not in operation or not isinstance(operation["responses"], dict):
        return "unknown"
    responses = operation["responses"]
    success_codes = sorted(
        code for code in responses if isinstance(code, str) and code.startswith("2")
    )
    if not success_codes:
        return "unknown"
    resp = responses[success_codes[0]]
    if not isinstance(resp, dict):
        return "unknown"
    if "content" not in resp or not isinstance(resp["content"], dict):
        return "void"
    content = resp["content"]
    if "application/json" in content and isinstance(content["application/json"], dict):
        media = content["application/json"]
        if "schema" in media and isinstance(media["schema"], dict):
            return _schema_to_ts(media["schema"], indent_level, shadowed_names)
    for media in content.values():
        if isinstance(media, dict) and "schema" in media and isinstance(media["schema"], dict):
            return _schema_to_ts(media["schema"], indent_level, shadowed_names)
    return "unknown"


def _render_operation_map(
    paths: dict[str, JsonValue],
    comp_parameters: dict[str, JsonValue],
    shadowed_names: set[str],
) -> str:
    """渲染包含全部操作元数据的 OpenApiOperationMap 接口。"""
    lines: list[str] = ["export interface OpenApiOperationMap {"]
    for path_key, raw_path_item in paths.items():
        if not isinstance(raw_path_item, dict):
            continue
        path_level_params: list[SchemaDict] = []
        if "parameters" in raw_path_item and isinstance(raw_path_item["parameters"], list):
            for raw_param in raw_path_item["parameters"]:
                if isinstance(raw_param, dict):
                    resolved = _resolve_parameter(raw_param, comp_parameters)
                    if resolved is not None:
                        path_level_params.append(resolved)

        for method in HTTP_METHODS:
            if method not in raw_path_item or not isinstance(raw_path_item[method], dict):
                continue
            operation = raw_path_item[method]
            if "operationId" not in operation or not isinstance(operation["operationId"], str):
                continue
            op_id = operation["operationId"]

            merged_params = list(path_level_params)
            if "parameters" in operation and isinstance(operation["parameters"], list):
                for raw_param in operation["parameters"]:
                    if isinstance(raw_param, dict):
                        resolved = _resolve_parameter(raw_param, comp_parameters)
                        if resolved is not None:
                            merged_params.append(resolved)

            path_params = [item for item in merged_params if "in" in item and item["in"] == "path"]
            query_params = [
                item for item in merged_params if "in" in item and item["in"] == "query"
            ]

            path_params_ts = _render_param_object(path_params, 2, shadowed_names)
            query_ts = _render_param_object(query_params, 2, shadowed_names)
            req_ts = _extract_request_body_type(operation, 2, shadowed_names)
            resp_ts = _extract_response_type(operation, 2, shadowed_names)

            lines.append(f"  {_format_property_key(op_id)}: {{")
            lines.append(f"    method: {_quote_ts_string(method.upper())}")
            lines.append(f"    path: {_quote_ts_string(path_key)}")
            lines.append(f"    pathParams: {path_params_ts}")
            lines.append(f"    query: {query_ts}")
            lines.append(f"    requestBody: {req_ts}")
            lines.append(f"    response: {resp_ts}")
            lines.append("  }")
    lines.append("}")
    return "\n".join(lines)


def generate_ts_from_spec(spec_path: Path) -> str:
    """读取 OpenAPI 3.1.0 YAML 文件并生成确定性的 TypeScript 契约代码。"""
    raw_text = spec_path.read_text(encoding="utf-8")
    loaded = yaml.safe_load(raw_text)
    if not isinstance(loaded, dict):
        raise ValueError(f"OpenAPI 规范顶层必须为字典: {spec_path}")

    components = (
        cast(dict[str, JsonValue], loaded["components"])
        if "components" in loaded and isinstance(loaded["components"], dict)
        else {}
    )
    schemas = (
        cast(dict[str, JsonValue], components["schemas"])
        if "schemas" in components and isinstance(components["schemas"], dict)
        else {}
    )
    comp_parameters = (
        cast(dict[str, JsonValue], components["parameters"])
        if "parameters" in components and isinstance(components["parameters"], dict)
        else {}
    )
    paths = (
        cast(dict[str, JsonValue], loaded["paths"])
        if "paths" in loaded and isinstance(loaded["paths"], dict)
        else {}
    )

    shadowed_names = {name for name in schemas if name in TS_BUILTIN_GENERIC_NAMES}

    sections: list[str] = [
        "// 此文件由 scripts/export_openapi_ts.py 自动生成，请勿手工修改。",
        "",
    ]

    for schema_name, raw_schema in schemas.items():
        if not isinstance(raw_schema, dict):
            continue
        sections.append(_render_named_schema(schema_name, raw_schema, shadowed_names))
        sections.append("")

    sections.append(_render_operation_map(paths, comp_parameters, shadowed_names))
    sections.append("")
    return "\n".join(sections)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="从 OpenAPI 草案生成 TypeScript 类型契约")
    parser.add_argument(
        "--spec",
        type=Path,
        default=DEFAULT_SPEC_PATH,
        help="OpenAPI YAML 规范文件路径",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT_PATH,
        help="生成的 TypeScript 文件路径",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="仅比对现有文件是否与生成器输出一致，不一致则返回非 0",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """命令行入口：生成或校验 TypeScript 契约文件。"""
    args = _parse_args(argv)
    spec_path: Path = args.spec
    out_path: Path = args.out
    generated = generate_ts_from_spec(spec_path)

    if args.check:
        if not out_path.exists():
            print(f"校验失败：目标文件不存在 -> {out_path}", file=sys.stderr)
            return 1
        actual = out_path.read_text(encoding="utf-8")
        if actual != generated:
            diff_lines = list(
                difflib.unified_diff(
                    actual.splitlines(),
                    generated.splitlines(),
                    fromfile=str(out_path),
                    tofile="<generated>",
                    n=2,
                )
            )
            preview = "\n".join(diff_lines[:40])
            print(f"校验失败：{out_path} 与 OpenAPI 规范不一致\n{preview}", file=sys.stderr)
            return 1
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(generated, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
