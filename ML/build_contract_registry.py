from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

CONTRACT_PATH = Path(__file__).resolve().parent.parent / "RULES_CONTRACT.md"
REGISTRY_PATH = Path(__file__).parent / "contract_registry.py"

EXPECTED_COUNTS = {
    "codes": 49,
    "params": 215,
    "required_params": 5,
    "scopes": 13,
    "roles": 12,
    "default_contexts": 7,
    "nested_models": 4,
}

MISSING = "__MISSING__"  # маркер обязательного параметра (нет значения по умолчанию)

# Разбор markdown-таблиц

def split_row(line: str) -> List[str]:
    """Разбить строку таблицы по неэкранированным '|'."""
    cells = re.split(r"(?<!\\)\|", line.strip())
    if cells and cells[0] == "":
        cells = cells[1:]
    if cells and cells[-1] == "":
        cells = cells[:-1]
    return [c.strip().replace("\\|", "|") for c in cells]


def is_table_line(line: str) -> bool:
    return line.strip().startswith("|")


def is_separator_line(line: str) -> bool:
    return bool(re.match(r"^\|[\s:|-]+\|?\s*$", line.strip()))


def extract_table(lines: List[str], start: int) -> tuple[List[List[str]], int]:
    """Извлечь первую таблицу, начиная с позиции start. Возвращает (строки, конец)."""
    rows: List[List[str]] = []
    i = start
    while i < len(lines) and not is_table_line(lines[i]):
        i += 1
    while i < len(lines) and is_table_line(lines[i]):
        if not is_separator_line(lines[i]):
            rows.append(split_row(lines[i]))
        i += 1
    return rows, i


def section_bounds(lines: List[str], header_pattern: str) -> tuple[int, int]:
    """Найти границы раздела по заголовку: (строка заголовка, строка следующего заголовка того же уровня)."""
    match = None
    for i, line in enumerate(lines):
        if re.match(header_pattern, line):
            match = i
            break
    if match is None:
        raise ValueError(f"Раздел не найден: {header_pattern}")
    level = len(re.match(r"^(#+)", lines[match]).group(1))
    end = len(lines)
    for j in range(match + 1, len(lines)):
        m = re.match(r"^(#+)\s", lines[j])
        if m and len(m.group(1)) <= level:
            end = j
            break
    return match, end

# Разбор типов и ограничений

def parse_type(type_raw: str) -> Dict[str, Any]:
    """Разобрать колонку «Тип» в структурную спецификацию."""
    t = type_raw.strip()
    optional = False
    m = re.match(r"^(.*?)\s+или\s+`null`$", t)
    if m:
        optional = True
        t = m.group(1).strip()
    spec = _parse_core(t)
    spec["optional"] = optional
    return spec


def _parse_core(t: str) -> Dict[str, Any]:
    if t == "boolean":
        return {"kind": "bool"}
    if t == "integer":
        return {"kind": "int"}
    if t == "number":
        return {"kind": "float"}
    if t == "string":
        return {"kind": "str"}
    if t == "string[]":
        return {"kind": "list", "item": {"kind": "str"}}
    if t == "typing.Dict[str, int]":
        return {"kind": "dict_str_int"}
    m = re.match(r"^\((.+)\)\[\]$", t)
    if m:
        values = re.findall(r"`([^`]+)`", m.group(1))
        if not values:
            raise ValueError(f"Не удалось разобрать перечисление: {t}")
        return {"kind": "list", "item": {"kind": "literal", "values": values}}
    m = re.match(r"^([A-Z]\w*)\[\]$", t)
    if m:
        return {"kind": "list", "item": {"kind": "model", "name": m.group(1)}}
    if re.fullmatch(r"`[^`]+`(\s*/\s*`[^`]+`)*", t):
        return {"kind": "literal", "values": re.findall(r"`([^`]+)`", t)}
    if re.fullmatch(r"[A-Z]\w*", t):
        return {"kind": "model", "name": t}
    raise ValueError(f"Неизвестный тип: {t!r}")


def parse_constraints(allowed_raw: str) -> Dict[str, Any]:
    """Извлечь числовые границы и ограничения длины из колонки «Допустимые значения»."""
    constraints: Dict[str, Any] = {}
    m = re.search(r"границы:\s*(-?[\d.]+)(?:\s*,\s*(-?[\d.]+))?", allowed_raw)
    if m:
        constraints["ge"] = float(m.group(1))
        if m.group(2) is not None:
            constraints["le"] = float(m.group(2))
    m = re.search(r"не меньше (-?[\d.]+)", allowed_raw)
    if m and "ge" not in constraints:
        constraints["ge"] = float(m.group(1))
    m = re.search(r"не больше (-?[\d.]+)", allowed_raw)
    if m and "le" not in constraints:
        constraints["le"] = float(m.group(1))
    m = re.search(r"(?<!не )больше (-?[\d.]+)", allowed_raw)
    if m:
        constraints["gt"] = float(m.group(1))
    m = re.search(r"длина не меньше (\d+)", allowed_raw)
    if m:
        constraints["min_length"] = int(m.group(1))
    return constraints


def parse_default(raw: str) -> Any:
    """Разобрать колонку «По умолчанию». MISSING — обязательный параметр."""
    raw = raw.strip()
    if raw in ("—", "-", ""):
        return MISSING
    if raw.startswith("7 служебных контекстов"):
        return "__DEFAULT_CONTEXTS__"
    stripped = raw.strip("`").strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    # Значение перечисления без кавычек: `any`, `continuous`, `by_first_mention`.
    if re.fullmatch(r"[A-Za-z_]\w*", stripped):
        return stripped
    # Что-то неожиданное — сохраняем, чтобы несоответствие всплыло в самопроверке.
    return {"__unparsed_default__": stripped}

# Парсинг разделов контракта

def parse_codes(lines: List[str]) -> Dict[str, Dict[str, Any]]:
    """§2.2: реестр кодов."""
    start, end = section_bounds(lines, r"^### 2\.2\.")
    rows, _ = extract_table(lines, start)
    codes: Dict[str, Dict[str, Any]] = {}
    for row in rows[1:]:
        if len(row) < 5:
            continue
        code = row[0].strip("`")
        allowed = re.findall(r"`([^`]+)`", row[3])
        codes[code] = {
            "title": row[1],
            "default_scope": row[2].strip("`"),
            "allowed_scopes": allowed,
            "default_strictness": row[4].strip("`"),
        }
    return codes


def parse_params_tables(lines: List[str]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """§2.3: таблицы параметров по кодам."""
    start, end = section_bounds(lines, r"^### 2\.3\.")
    params: Dict[str, Dict[str, Dict[str, Any]]] = {}
    i = start
    current_code: Optional[str] = None
    while i < end:
        m = re.match(r"^#### `(\w+)` — (.+)", lines[i])
        if m:
            current_code = m.group(1)
            params[current_code] = {}
            i += 1
            continue
        if current_code and is_table_line(lines[i]):
            rows, i = extract_table(lines, i)
            for row in rows[1:]:
                if len(row) < 7:
                    continue
                key = row[0].strip("`")
                params[current_code][key] = {
                    "type": parse_type(row[1]),
                    "required": row[2].strip() == "да",
                    "default": parse_default(row[3]),
                    "constraints": parse_constraints(row[4]),
                    "description": row[5],
                    "example": row[6],
                }
            continue
        i += 1
    return params


def parse_nested_models(lines: List[str]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """§2.4: вложенные модели (FontExpectation и т.д.)."""
    start, end = section_bounds(lines, r"^### 2\.4\.")
    models: Dict[str, Dict[str, Dict[str, Any]]] = {}
    i = start
    current: Optional[str] = None
    while i < end:
        m = re.match(r"^#### `?(\w+)`?\s*$", lines[i].strip())
        if m:
            current = m.group(1)
            models[current] = {}
            i += 1
            continue
        if current and is_table_line(lines[i]):
            rows, i = extract_table(lines, i)
            for row in rows[1:]:
                if len(row) < 7:
                    continue
                key = row[0].strip("`")
                models[current][key] = {
                    "type": parse_type(row[1]),
                    "required": row[2].strip() == "да",
                    "default": parse_default(row[3]),
                    "constraints": parse_constraints(row[4]),
                    "description": row[5],
                    "example": row[6],
                }
            continue
        i += 1
    return models


def parse_scopes(lines: List[str]) -> Dict[str, Dict[str, Any]]:
    """§3: области проверки."""
    start, end = section_bounds(lines, r"^## 3\.")
    rows, _ = extract_table(lines, start)
    scopes: Dict[str, Dict[str, Any]] = {}
    for row in rows[1:]:
        if len(row) < 4:
            continue
        scope = row[0].strip("`")
        scopes[scope] = {
            "label": row[1],
            "description": row[2],
            "codes": re.findall(r"`([^`]+)`", row[3]),
        }
    return scopes


def parse_roles(lines: List[str]) -> Dict[str, str]:
    """§4.3: роли заголовков."""
    start, end = section_bounds(lines, r"^### 4\.3\.")
    rows, _ = extract_table(lines, start)
    return {row[0].strip("`"): row[1] for row in rows[1:] if len(row) >= 2}


def parse_contexts(lines: List[str]) -> Dict[str, Dict[str, Any]]:
    """§4.4: контексты абзацев."""
    start, end = section_bounds(lines, r"^### 4\.4\.")
    rows, _ = extract_table(lines, start)
    contexts: Dict[str, Dict[str, Any]] = {}
    for row in rows[1:]:
        if len(row) < 3:
            continue
        contexts[row[0].strip("`")] = {
            "description": row[1],
            "default_excluded": row[2].strip() == "да",
        }
    return contexts


def parse_contract(contract_path: Path = CONTRACT_PATH) -> Dict[str, Any]:
    lines = contract_path.read_text(encoding="utf-8").splitlines()
    registry = {
        "format_version": "2.2.0",
        "codes": parse_codes(lines),
        "params": parse_params_tables(lines),
        "nested_models": parse_nested_models(lines),
        "scopes": parse_scopes(lines),
        "roles": parse_roles(lines),
        "contexts": parse_contexts(lines),
    }
    _self_check(registry)
    return registry


def _self_check(registry: Dict[str, Any]) -> None:
    codes = registry["codes"]
    params = registry["params"]
    total_params = sum(len(v) for v in params.values())
    required_params = sum(
        1 for code_params in params.values() for p in code_params.values() if p["required"]
    )
    default_contexts = [k for k, v in registry["contexts"].items() if v["default_excluded"]]

    checks = [
        ("codes", len(codes)),
        ("params", total_params),
        ("required_params", required_params),
        ("scopes", len(registry["scopes"])),
        ("roles", len(registry["roles"])),
        ("default_contexts", len(default_contexts)),
        ("nested_models", len(registry["nested_models"])),
    ]
    errors = [
        f"{name}: ожидалось {EXPECTED_COUNTS[name]}, получено {actual}"
        for name, actual in checks
        if actual != EXPECTED_COUNTS[name]
    ]
    missing_params = set(codes) - set(params)
    if missing_params:
        errors.append(f"Коды без таблицы params: {sorted(missing_params)}")

    # Перекрёстная проверка: области из §2.2 совпадают со списком кодов в §3.
    for code, info in codes.items():
        for scope in info["allowed_scopes"]:
            if scope not in registry["scopes"]:
                errors.append(f"{code}: неизвестная область '{scope}'")
            elif code not in registry["scopes"][scope]["codes"]:
                errors.append(f"{code}: область '{scope}' не подтверждена таблицей §3")

    # Значения по умолчанию должны разбираться как JSON.
    for code, code_params in params.items():
        for key, p in code_params.items():
            if isinstance(p["default"], dict) and "__unparsed_default__" in p["default"]:
                errors.append(f"{code}.{key}: не разобрано значение по умолчанию {p['default']}")
    for model, fields in registry["nested_models"].items():
        for key, p in fields.items():
            if isinstance(p["default"], dict) and "__unparsed_default__" in p["default"]:
                errors.append(f"{model}.{key}: не разобрано значение по умолчанию {p['default']}")

    if errors:
        raise ValueError("Самопроверка реестра не пройдена:\n  " + "\n  ".join(errors))

HEADER = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
СГЕНЕРИРОВАНО из RULES_CONTRACT.md скриптом build_contract_registry.py.
Не редактировать вручную: изменения вносятся в контракт, затем
`python build_contract_registry.py` перегенерирует этот файл.

Формат контракта: {version}.
"""
from __future__ import annotations

# Маркер обязательного параметра (нет значения по умолчанию).
MISSING = "__MISSING__"

# Маркер значения по умолчанию «7 служебных контекстов (§4.4)».
DEFAULT_CONTEXTS = "__DEFAULT_CONTEXTS__"

'''


def emit_registry(registry: Dict[str, Any], output_path: Path = REGISTRY_PATH) -> None:
    import pprint

    parts = [HEADER.format(version=registry["format_version"])]
    for name in ("codes", "params", "nested_models", "scopes", "roles", "contexts"):
        var_name = name.upper()
        data = registry[name]
        parts.append(f"{var_name} = ")
        parts.append(pprint.pformat(data, width=100, sort_dicts=True))
        parts.append("\n\n")
    parts.append(
        "DEFAULT_EXCLUDED_CONTEXTS = [\n"
        + "".join(
            f"    {key!r},\n"
            for key, value in registry["contexts"].items()
            if value["default_excluded"]
        )
        + "]\n"
    )
    output_path.write_text("".join(parts), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="Только сверить существующий реестр с контрактом, не перезаписывать")
    args = parser.parse_args()

    registry = parse_contract()
    if args.check:
        import contract_registry as existing
        for name in ("codes", "params", "nested_models", "scopes", "roles", "contexts"):
            if getattr(existing, name.upper()) != registry[name]:
                print(f"[FAIL] {name.upper()} расходится с RULES_CONTRACT.md")
                return 1
        print("[OK] contract_registry.py соответствует RULES_CONTRACT.md")
        return 0

    emit_registry(registry)
    total = sum(len(v) for v in registry["params"].values())
    print(f"[OK] Реестр сгенерирован: {len(registry['codes'])} кодов, "
          f"{total} ключей params, {len(registry['scopes'])} областей, "
          f"{len(registry['roles'])} ролей -> {REGISTRY_PATH.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
