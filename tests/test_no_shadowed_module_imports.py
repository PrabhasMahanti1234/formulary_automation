"""A name imported once at module level must not be re-imported inside a
function body -- Python scopes a name as local to a function the moment any
`import`/`from ... import` binds it *anywhere* inside that function, no
matter which branch actually runs. A second, local `from
formularyone.discovery.resolver import ResolveResult` inside `main()`'s
``if args.url:`` branch shadowed the module-level import used by the static-
discovery loop a few hundred lines later, in the branch that runs when
``args.url`` is *not* given -- exactly the ordinary, no-``--url`` case. That
loop referenced ``ResolveResult`` before the shadowing local import ever ran,
raising ``UnboundLocalError: local variable 'ResolveResult' referenced
before assignment`` on every ordinary run that hit the static-discovery
clock (live-verified via `TestDefunctPayer::test_ignore_service_area_overrides_the_short_circuit`
and the on-device authoritative suite before this fix).

This test guards the seam itself -- any module-level name reused as a local
import anywhere in `formulary_scraper.py` -- not just this one instance, the
same way `test_reach_is_more_than_crawl_pages.py` guards `REACH_STAT_KEYS`
rather than one call site.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

SCRAPER_PATH = REPO_ROOT / "formulary_scraper.py"


def _module_level_import_names(tree: ast.Module) -> set:
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
    return names


def _locally_shadowed_names(tree: ast.Module, module_names: set) -> dict:
    """{function_qualname: {shadowed names}} for every function that
    re-imports a module-level name anywhere in its own body (not counting
    nested function defs, which have their own scope)."""
    shadowed = {}

    class FuncVisitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            local_imports = set()
            for child in ast.walk(node):
                if child is node:
                    continue
                if isinstance(child, ast.FunctionDef):
                    continue  # nested function: its own scope
                if isinstance(child, (ast.Import, ast.ImportFrom)):
                    for alias in child.names:
                        local_imports.add(alias.asname or alias.name.split(".")[0])
            hit = local_imports & module_names
            if hit:
                shadowed[node.name] = hit
            self.generic_visit(node)

    FuncVisitor().visit(tree)
    return shadowed


def test_no_function_locally_reimports_a_module_level_name():
    tree = ast.parse(SCRAPER_PATH.read_text(encoding="utf-8"))
    module_names = _module_level_import_names(tree)
    shadowed = _locally_shadowed_names(tree, module_names)
    assert not shadowed, (
        "these functions re-import a name already imported at module level, "
        "which silently shadows it for the WHOLE function body (an "
        "UnboundLocalError waiting for whichever branch skips the local "
        f"import): {shadowed}"
    )


def test_resolve_result_specifically_is_only_imported_once_at_module_level():
    """The exact regression, pinned by name in case the general guard above
    is ever loosened."""
    tree = ast.parse(SCRAPER_PATH.read_text(encoding="utf-8"))
    module_names = _module_level_import_names(tree)
    assert "ResolveResult" in module_names
    shadowed = _locally_shadowed_names(tree, module_names)
    for names in shadowed.values():
        assert "ResolveResult" not in names
