"""Run one user-approved Python plugin in a disposable child process.

The child isolates crashes and retains the user's permissions. Avoid app
initialization, logging or settings imports even in the frozen executable.
"""

import json
import os
import sys
from contextlib import redirect_stdout
from typing import Any


def main() -> int:
    if sys.stdin is None or sys.stdout is None:
        return 1
    packet = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    output = sys.stdout.buffer
    namespace: dict[str, Any] = {"__name__": "openwhisper_plugin"}
    try:
        # Reserve stdout for the protocol. A plugin's prints and exceptions may
        # contain the transcript, credentials or other private data.
        with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink):
            code = compile(packet["source"], "<plugin>", "exec")
            if packet["request"] is None:
                # Unapproved source. Check the signature without evaluating
                # decorators, default values, imports or top-level code.
                import ast

                tree = ast.parse(packet["source"])
                if not any(
                    isinstance(node, ast.FunctionDef)
                    and node.name == "handle"
                    and len(node.args.posonlyargs) + len(node.args.args) == 2
                    and not node.args.kwonlyargs
                    for node in tree.body
                ):
                    return 3
                output.write(b"{}")
                return 0
            exec(code, namespace)
            reply = namespace["handle"](packet["request"], packet["options"])
            data = json.dumps(
                {} if reply is None else reply, ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
    except BaseException as exc:
        line = exc.lineno if isinstance(exc, SyntaxError) else 0
        tb = exc.__traceback__
        while tb:
            if tb.tb_frame.f_code.co_filename == "<plugin>":
                line = tb.tb_lineno
            tb = tb.tb_next
        output.write(str(line or 0).encode("ascii"))
        return 2
    output.write(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
