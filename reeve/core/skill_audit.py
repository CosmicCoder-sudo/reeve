"""A static audit of a skill's scripts: what running one would touch.

The trust scan judges a skill folder as INSTRUCTIONS the model will
read; this pass judges each script as CODE the model may be talked into
running. Python files get a real AST walk (imports, calls, write modes);
anything non-Python stays unaudited — static review honestly cannot see
what a shell script will do. The verdict gates the runner: safe runs
free, caution asks the owner through the guard, dangerous refuses
outright (obfuscated or shell-layered code would have the owner approve
something this review cannot see).

Deliberately conservative: the audit names what it can see, and
everything it cannot see lands on the caution side.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

SAFE = "safe"
CAUTION = "caution"
DANGEROUS = "dangerous"

# Imports that alone name the risk. Network and process work is visible
# to the owner — caution. Raw memory access and dynamic code loading
# hide what actually happens — dangerous.
_DANGEROUS_MODULES = {"ctypes", "cffi", "importlib"}
_NETWORK_MODULES = {
    "socket", "ssl", "http", "urllib", "urllib.request", "urllib.parse",
    "requests", "httpx", "ftplib", "smtplib", "telnetlib", "webbrowser",
}
_PROCESS_MODULES = {"subprocess", "multiprocessing", "pty"}

# Bare calls with no honest reason in a skill utility.
_DANGEROUS_BUILTINS = {"eval", "exec", "compile", "__import__"}
# Attribute calls where the shell layer would hide the real command.
_DANGEROUS_ATTRS = {
    ("os", "system"), ("os", "popen"), ("os", "execv"), ("os", "execve"),
    ("os", "fork"), ("shutil", "rmtree"),
}
# Destructive-but-visible file operations: the owner judges them.
_CAUTION_ATTRS = {
    ("os", "remove"), ("os", "unlink"), ("os", "rename"), ("os", "renames"),
    ("os", "chmod"), ("os", "chown"), ("shutil", "move"), ("shutil", "copy"),
}
_WRITE_ATTRS = {"write_text", "write_bytes", "unlink", "mkdir", "rmdir", "touch"}


@dataclass
class ScriptVerdict:
    """What the audit saw, with the reasons in the owner's words."""

    verdict: str  # safe | caution | dangerous
    reasons: list[str] = field(default_factory=list)


def _root_name(node: ast.expr) -> str:
    """The leftmost name of a dotted expression: os.path.join → «os»."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else ""


def _attr_chain(node: ast.expr) -> tuple[str, str]:
    """(root, attribute) of a two-link call like os.system or shutil.rmtree."""
    if isinstance(node, ast.Attribute):
        return _root_name(node.value), node.attr
    return "", ""


class _Walker(ast.NodeVisitor):
    def __init__(self) -> None:
        self.dangerous: list[str] = []
        self.caution: list[str] = []

    def _note(self, bucket: list[str], text: str) -> None:
        if text not in bucket:
            bucket.append(text)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            root = alias.name.split(".")[0]
            self._judge_module(root, alias.name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module:
            root = node.module.split(".")[0]
            self._judge_module(root, node.module)
        if any(alias.name == "*" for alias in node.names):
            self._note(self.caution, "import *: имена скрыты, поведение не проследить")
        self.generic_visit(node)

    def _judge_module(self, root: str, full: str) -> None:
        if root in _DANGEROUS_MODULES:
            self._note(self.dangerous, f"модуль {root}: динамический код или доступ к памяти — аудит не видит, что он делает")
        elif root in _NETWORK_MODULES:
            self._note(self.caution, f"сеть: {full}")
        elif root in _PROCESS_MODULES:
            self._note(self.caution, f"запуск процессов: {full}")

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id in _DANGEROUS_BUILTINS:
            self._note(self.dangerous, f"динамический код: {node.func.id}() — исполняет строку как программу")
        if isinstance(node.func, ast.Attribute):
            root, attr = _attr_chain(node.func)
            if (root, attr) in _DANGEROUS_ATTRS:
                self._note(self.dangerous, f"{root}.{attr}(): оболочка/удаление дерева — реальную команду не видно")
            elif (root, attr) in _CAUTION_ATTRS:
                self._note(self.caution, f"{root}.{attr}(): меняет файлы вне контроля инструментов")
            elif attr in _WRITE_ATTRS:
                self._note(self.caution, f".{attr}(): запись файлов")
            if root == "subprocess" and attr in ("run", "call", "check_call", "check_output", "Popen"):
                for keyword in node.keywords:
                    if keyword.arg == "shell" and getattr(keyword.value, "value", False) is True:
                        self._note(self.dangerous, "subprocess c shell=True: команда собирается на лету, аудит её не видит")
        if isinstance(node.func, ast.Name) and node.func.id == "open":
            mode = ""
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                mode = str(node.args[1].value)
            for keyword in node.keywords:
                if keyword.arg == "mode" and isinstance(keyword.value, ast.Constant):
                    mode = str(keyword.value.value)
            if any(mark in mode for mark in ("w", "a", "x", "+")):
                self._note(self.caution, "open(...) на запись: файлы меняются мимо инструментов")
        self.generic_visit(node)


def classify_script(path: Path) -> ScriptVerdict:
    """Audit one Python script; everything unreadable stays cautious.

    A syntax error is not a danger by itself (the script would merely
    crash) — but it can also be deliberate obfuscation, so the owner's
    guard decides, not the audit."""
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return ScriptVerdict(CAUTION, [f"не удалось прочитать ({exc.__class__.__name__})"])
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return ScriptVerdict(CAUTION, [f"не парсится как Python ({exc.msg}) — возможно, обфускация"])
    walker = _Walker()
    walker.visit(tree)
    if walker.dangerous:
        return ScriptVerdict(DANGEROUS, walker.dangerous)
    if walker.caution:
        return ScriptVerdict(CAUTION, walker.caution)
    return ScriptVerdict(SAFE, [])
