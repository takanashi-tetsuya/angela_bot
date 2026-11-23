"""Container entry point. Standard input contains only files selected for this test."""
import json
from pathlib import Path
import sys
import unittest

request = json.load(sys.stdin)
root = Path("/work")
for name, source in request["files"].items():
    target = root / name
    if root not in target.resolve().parents or target.suffix != ".py":
        raise ValueError("Invalid test input")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
sys.path.insert(0, str(root))
test = root / request["entry"]
sys.path.insert(0, str(test.parent))
import importlib.util

spec = importlib.util.spec_from_file_location("angela_user_tests", test)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
suite = unittest.defaultTestLoader.loadTestsFromModule(module)
if not suite.countTestCases():
    print("No unittest cases discovered", file=sys.stderr)
    sys.exit(5)
sys.exit(0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1)
