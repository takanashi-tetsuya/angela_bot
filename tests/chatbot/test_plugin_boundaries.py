"""Keep the service and the independent application plugins behind their contracts."""
import ast
from pathlib import Path


def test_only_plugin_manager_selects_concrete_plugins():
    root = Path(__file__).resolve().parents[2]
    boundaries = {
        "services/core": ("packages.plugins",),
        "packages/protocol/contracts": ("services", "packages.plugins"),
        "packages/plugins/memory": ("services", "packages.plugins.psychology"),
        "packages/plugins/voice": ("services", "packages.plugins.memory", "packages.plugins.psychology"),
        "packages/plugins/psychology": ("services", "packages.plugins.memory"),
    }
    for component, forbidden in boundaries.items():
        directory = root / component
        assert (directory / "__init__.py").is_file(), component
        for file in directory.rglob("*.py"):
            if file == root / "services/core/plugin_manager.py":
                continue
            imports = set()
            for node in ast.walk(ast.parse(file.read_text())):
                if isinstance(node, ast.Import):
                    imports.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                    imports.update(f"{node.module}.{alias.name}" for alias in node.names)
            violations = [name for name in imports if any(name == f or name.startswith(f + ".") for f in forbidden)]
            assert not violations, (file.relative_to(root), violations)
