"""Keep the transport, memory and psychology independently importable."""
import ast
from pathlib import Path


def test_only_composition_selects_concrete_plugins():
    root = Path(__file__).resolve().parents[2]
    for component in ("chatbot", "plugins/memory", "plugins/psychology", "plugin_api"):
        for file in (root / component).rglob("*.py"):
            imports = set()
            for node in ast.walk(ast.parse(file.read_text())):
                if isinstance(node, ast.Import):
                    imports.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                    imports.add(node.module)
            if component == "chatbot":
                if file == root / "chatbot/composition.py":
                    continue
                forbidden = ("plugins",)
            elif component == "plugin_api":
                forbidden = ("chatbot", "plugins")
            else:
                sibling = "plugins.psychology" if component == "plugins/memory" else "plugins.memory"
                forbidden = ("chatbot", sibling)
            violations = [name for name in imports if any(name == f or name.startswith(f + ".") for f in forbidden)]
            assert not violations, (file.relative_to(root), violations)
