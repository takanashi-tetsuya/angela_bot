"""Review a granted source or report the outcome of a sandboxed development task."""
import ast
from difflib import unified_diff


def analyze(context, text: str) -> dict:
    args = context.arguments
    if context.tool == "write_file":
        return {"summary": "指定檔案已由 Gateway 寫入。", "finding": "write_confirmed", "excerpts": []}
    if context.tool == "run_tests":
        return {"summary": "授權的 unittest 執行成功。", "finding": "tests_passed",
                "excerpts": text.splitlines()[-3:]}
    if not args["path"].endswith(".py"):
        return {"summary": "已讀取授權的開發檔案。", "finding": "source_observed",
                "excerpts": [line[:240] for line in text.splitlines()[:2]]}
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError) as error:
        line = getattr(error, "lineno", None)
        return {"summary": f"Python 語法檢查失敗，位置在第 {line or '?'} 行。", "finding": "syntax_error",
                "excerpts": [], "location": line}
    functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for function in functions:
        if any(isinstance(arg, (ast.List, ast.Dict, ast.Set)) for arg in
               [*function.args.defaults, *function.args.kw_defaults]):
            return {"summary": f"第 {function.lineno} 行的 {function.name} 使用可變預設參數。",
                    "finding": "mutable_default", "location": function.lineno, "excerpts": []}
    return {"summary": f"Python 語法檢查通過，讀取到 {len(functions)} 個函式定義。",
            "finding": "source_reviewed", "excerpts": [n.name for n in functions[:5]]}


def propose_patch(context, source: str, generate) -> str:
    """A replaceable, tool-free local generator may propose text for human review."""
    if context.role != "coding" or context.tool != "read_file":
        raise ValueError("A code proposal requires a granted source read")
    path = context.arguments["path"]
    if len(source.encode()) > 8192:
        raise ValueError("Source exceeds the workspace file limit")
    proposed = generate(context.goal, path, source)
    if not isinstance(proposed, str) or len(proposed.encode()) > 8192 or "\x00" in proposed:
        raise ValueError("Invalid draft")
    if path.endswith(".py"):
        ast.parse(proposed)
    return "".join(unified_diff(source.splitlines(keepends=True), proposed.splitlines(keepends=True),
                                fromfile="a/" + path, tofile="b/" + path))


def default_patch(context, source: str) -> str:
    """Draft the smallest source edit for a mutable empty default in a Python block."""
    if not context.arguments["path"].endswith(".py"):
        return ""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return ""
    lines = source.encode().splitlines(keepends=True)
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        parameters = [*fn.args.posonlyargs, *fn.args.args]
        defaults = list(zip(parameters[len(parameters) - len(fn.args.defaults):], fn.args.defaults))
        defaults.extend(zip(fn.args.kwonlyargs, fn.args.kw_defaults))
        for parameter, value in defaults:
            if value is None or ast.get_source_segment(source, value) not in {"[]", "{}"}:
                continue
            docstring = ast.get_docstring(fn, clean=False) is not None
            if len(fn.body) <= int(docstring):
                continue
            first = fn.body[int(docstring)]
            # A decorator belongs to the first statement and must stay adjacent
            # to its definition when inserting an initializer.
            first_line = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", ()))])
            if first_line <= value.end_lineno or value.lineno != value.end_lineno:
                continue
            i, j = value.lineno - 1, first_line - 1
            prefix = lines[j][:first.col_offset]
            if prefix.strip():
                continue
            old = lines[i][value.col_offset:value.end_col_offset]
            name = parameter.arg.encode()
            newline = b"\r\n" if lines[j].endswith(b"\r\n") else b"\n"
            inside = b"\t" if prefix.endswith(b"\t") else b"    "
            draft = list(lines)
            draft[i] = lines[i][:value.col_offset] + b"None" + lines[i][value.end_col_offset:]
            draft[j:j] = [prefix + b"if " + name + b" is None:" + newline,
                          prefix + inside + name + b" = " + old + newline]
            return propose_patch(context, source, lambda *_: b"".join(draft).decode())
    return ""
