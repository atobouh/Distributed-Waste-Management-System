"""The class diagrams in the Feature 30 reference page must match the code.

docs/requests/reference/request-creation-cas.md draws the code structure and the
error hierarchy. This test reads those Mermaid diagrams and checks every class,
method (with its leading parameters), field, enum value, parent class, HTTP
status and error code against app/. It also checks that no error class and no
public RequestStore method is missing from the drawing.
"""

from __future__ import annotations

import dataclasses
import importlib
import inspect
import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from app import cas, errors, store, transitions
from app.errors import RequestServiceError
from app.store import RequestStore
from app.transitions import RequestState

PAGE = (
    Path(__file__).resolve().parents[3]
    / "docs"
    / "requests"
    / "reference"
    / "request-creation-cas.md"
)
MODULES: tuple[ModuleType, ...] = (store, cas, errors, transitions)
CLASS_BLOCK = re.compile(r"^\s*class (\w+)\s*\{(.*?)\}", re.MULTILINE | re.DOTALL)
INHERITS = re.compile(r"^\s*(\w+) <\|-- (\w+)\s*$", re.MULTILINE)
METHOD = re.compile(r"^\+(\w+)\(([^)]*)\)")
FIELD = re.compile(r"^\+\w+ (\w+)$")
ERROR_LABEL = re.compile(r"^(\d{3}) ([A-Z_]+)$")


def _diagrams() -> list[str]:
    text = PAGE.read_text(encoding="utf-8")
    blocks = re.findall(r"```mermaid\n(classDiagram\n.*?)```", text, re.DOTALL)
    assert len(blocks) == 2, "expected the code-structure and the error diagrams"
    return blocks


def _classes() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for block in _diagrams():
        for name, body in CLASS_BLOCK.findall(block):
            found[name] = [line.strip() for line in body.strip().splitlines() if line.strip()]
    return found


def _lookup(name: str) -> Any:
    for module in MODULES:
        if hasattr(module, name):
            return getattr(module, name)
    raise AssertionError(f"diagram class {name} does not exist in app/")


def _has_field(cls: type, name: str) -> bool:
    if dataclasses.is_dataclass(cls) and name in {f.name for f in dataclasses.fields(cls)}:
        return True
    if any(name in getattr(k, "__annotations__", {}) for k in cls.__mro__):
        return True
    if hasattr(cls, name):
        return True
    if issubclass(cls, Exception):  # set in __init__, e.g. RequestServiceError.message
        return hasattr(cls("probe"), name)
    return False


def _check_method(owner: Any, name: str, params: str) -> None:
    func = getattr(owner, name, None)
    assert callable(func), f"{owner.__name__}.{name} is drawn but does not exist"
    drawn = [p.strip() for p in params.split(",") if p.strip()]
    real = [p for p in inspect.signature(func).parameters if p != "self"]
    assert real[: len(drawn)] == drawn, f"{owner.__name__}.{name}: drawn {drawn}, code {real}"


@pytest.mark.parametrize("name", sorted(_classes()))
def test_every_drawn_class_matches_the_code(name: str) -> None:
    lines = _classes()[name]
    if "<<module>>" in lines:
        owner: Any = importlib.import_module(f"app.{name}")
    else:
        owner = _lookup(name)
    if "<<enumeration>>" in lines:
        assert {line for line in lines if not line.startswith("<<")} == {s.value for s in owner}
        return
    for line in lines:
        if line.startswith("<<"):
            continue
        if m := METHOD.match(line):
            _check_method(owner, m.group(1), m.group(2))
        elif m := FIELD.match(line):
            assert _has_field(owner, m.group(1)), f"{name}.{m.group(1)} is drawn but missing"
        elif m := ERROR_LABEL.match(line):
            assert (owner.status_code, owner.code) == (int(m.group(1)), m.group(2)), name
        else:
            raise AssertionError(f"cannot read diagram line {line!r} in class {name}")


def test_drawn_inheritance_is_real() -> None:
    pairs = [p for block in _diagrams() for p in INHERITS.findall(block)]
    assert pairs
    for parent, child in pairs:
        assert issubclass(_lookup(child), _lookup(parent)), f"{child} is not a {parent}"


def test_every_error_class_is_drawn() -> None:
    real = {
        name
        for name, obj in vars(errors).items()
        if isinstance(obj, type) and issubclass(obj, RequestServiceError)
    }
    assert real <= set(_classes())


def test_every_public_store_method_is_drawn() -> None:
    public = {n for n, _ in inspect.getmembers(RequestStore, callable) if not n.startswith("_")}
    drawn = {m.group(1) for line in _classes()["RequestStore"] if (m := METHOD.match(line))}
    assert public == drawn


def test_enum_is_the_lifecycle_enum() -> None:
    assert "RequestState" in _classes() and RequestState.REQUESTED.value == "REQUESTED"
