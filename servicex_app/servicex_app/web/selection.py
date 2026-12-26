"""Display stored selections without executing the submitted code."""

import ast
import base64
import re

import black
import qastle


class _ReadableQuery(ast.NodeTransformer):
    """Restore func_adl method chains and omit generated backend metadata."""

    def visit_Call(self, node):
        if isinstance(node.func, ast.Name) and node.args:
            name = node.func.id
            if name == "MetaData":
                return self.visit(node.args[0])
            if name in qastle.linq_operator_names:
                node.func = ast.Attribute(
                    value=node.args.pop(0), attr=name, ctx=ast.Load()
                )
        return self.generic_visit(node)


def selection_source(selection: str) -> str | None:
    """Return the Python view, or None to display the original selection."""
    text = (selection or "").strip()
    if not text:
        return None

    if text.startswith("("):
        # Bound parsing work on the request page for unusually large selections.
        if len(text) > 256 * 1024:
            return None
        try:
            tree = qastle.text_ast_to_python_ast(text)
            source = ast.unparse(_ReadableQuery().visit(tree))
            return black.format_str(source, mode=black.Mode(line_length=88)).strip()
        except Exception:
            # Qastle and Black can raise several errors for unsupported syntax.
            return None

    # Python queries are stored as base64. Leave JSON and plain text alone.
    try:
        encoded = "".join(text.splitlines())
        source = base64.b64decode(encoded, validate=True).decode()
    except ValueError:
        return None
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", source):
        return None
    return source
