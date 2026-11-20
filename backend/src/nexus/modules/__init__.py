"""Bounded-context modules (identity, knowledge, gateway, ...). Populated from M1 onward.

Rule: a module exposes its public API via ``service.py`` and owns its tables. Modules never
import another module's ORM models or repositories (enforced by import-linter).
"""
