"""Core layer: pure-Python Git logic on top of pygit2 and the system git CLI.

Hard rule (docs/DEVELOPMENT_RULES.md): modules in this package MUST NOT import
PySide6, textual, rich, viewmodels, or tui. Core stays completely UI-agnostic
so it can be tested headless without any TUI event loop.
"""
