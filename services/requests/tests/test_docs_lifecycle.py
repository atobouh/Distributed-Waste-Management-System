"""The lifecycle diagram in the docs must match the code's transition table.

docs/requests/index.md draws the lifecycle for readers; app/transitions.py
enforces it. If someone changes one and forgets the other, this test fails,
so the documentation cannot silently drift from the behaviour.
"""

import re
from pathlib import Path

from app.transitions import ALLOWED_TRANSITIONS, RequestState

DOC = Path(__file__).resolve().parents[3] / "docs" / "requests" / "index.md"
EDGE = re.compile(r"^\s*([A-Z_]+)\s*-->\s*([A-Z_]+)\b", re.MULTILINE)


def _diagram_edges() -> set[tuple[str, str]]:
    text = DOC.read_text(encoding="utf-8")
    block = text.split("```mermaid\nstateDiagram-v2", 1)[1].split("```", 1)[0]
    return set(EDGE.findall(block))


def test_docs_lifecycle_matches_transition_table() -> None:
    code_edges = {
        (src.value, dst.value) for src, targets in ALLOWED_TRANSITIONS.items() for dst in targets
    }
    assert _diagram_edges() == code_edges


def test_docs_lifecycle_names_every_state() -> None:
    states = {s for edge in _diagram_edges() for s in edge}
    assert states == {s.value for s in RequestState}
