"""Domain packs: ground-truth conceptual models, one ``<name>/domain.json`` each (PRD §3.10).

They live inside the package so the wheel and sdist ship them. The evaluation harness
(``eval.domain_loader``) and automatic domain detection (``domain_detect``) both read
them from here; before, they sat at the repository root and a PyPI install had none.
"""

from __future__ import annotations

from pathlib import Path

DOMAINS_DIR = Path(__file__).resolve().parent
