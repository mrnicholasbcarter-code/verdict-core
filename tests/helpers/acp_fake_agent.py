"""Scripted fake ACP agent for tests/test_acp_client.py.

Newline-delimited JSON-RPC on stdin and stdout. The behaviour is chosen by
``FAKE_ACP_MODE``. It starts one helper child in its own process group (as a
real agent does), and appends its own pid and the child's to ``FAKE_ACP_PIDS``
so the tests can prove the whole group is gone. No model, no network.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time

MODE = os.environ["FAKE_ACP_MODE"]
PERM_ID = int(os.environ.get("FAKE_ACP_PERM_ID", "0"))
SECRET_TEXT = "key sk-abcdefgh12345678 and vwa1.literal-secret-value"


def out(obj: object) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def reply(i: int, result: dict) -> None:
    out({"jsonrpc": "2.0", "id": i, "result": result})


def update(u: dict) -> None:
    out(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "ses_fake", "update": u},
        }
    )


def chunk(text: str) -> None:
    update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})


model = "m-a"


def config_options() -> list[dict]:
    values = [
        {"value": "m-a", "name": "A"},
        {"group": "more", "name": "More", "options": [{"value": "m-b", "name": "B"}]},
    ]
    return [
        {
            "id": "model",
            "category": "model",
            "type": "select",
            "currentValue": model,
            "options": values,
        }
    ]


def read() -> dict | None:
    line = sys.stdin.readline()
    return json.loads(line) if line else None


OPTIONS = [
    {"optionId": "once", "kind": "allow_once", "name": "Allow once"},
    {"optionId": "always", "kind": "allow_always", "name": "Always"},
    {"optionId": "reject", "kind": "reject_once", "name": "Reject"},
]


def ask_client(request_id: int, method: str, params: dict) -> dict:
    out({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    while (reply_msg := read()) is not None:
        if "method" not in reply_msg:  # skip notifications (a cancel) that cross our request
            assert reply_msg["id"] == request_id
            return reply_msg
    raise SystemExit(0)


def prompt(i: int, cwd: str) -> None:
    if MODE == "empty":  # a turn that ends with no text and no tool call
        reply(i, {"stopReason": "end_turn"})
        return
    chunk(f"cwd={cwd};")
    if MODE == "env-echo":
        chunk("env=" + json.dumps(sorted(os.environ)))
        reply(i, {"stopReason": "end_turn"})
    elif MODE == "snake-usage":
        reply(i, {"stopReason": "end_turn", "usage": {"input_tokens": 4, "output_tokens": 2}})
    elif MODE == "normal":
        update({"sessionUpdate": "available_commands_update", "availableCommands": []})
        update({"sessionUpdate": "session_info_update", "_meta": {"x-fake/retry": {"attempt": 2}}})
        call = {"toolCallId": "call_1", "title": "write", "kind": "edit", "locations": []}
        update({"sessionUpdate": "tool_call", "status": "pending", "rawInput": {}, **call})
        done = {**call, "locations": [{"path": "/work/out.txt"}]}
        update({"sessionUpdate": "tool_call_update", "status": "completed", **done})
        chunk("done")
        update({"sessionUpdate": "usage_update", "used": 5, "size": 100})
        reply(
            i,
            {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 11, "outputTokens": 7, "totalTokens": 18},
            },
        )
    elif MODE == "pending-permission":
        out(
            {
                "jsonrpc": "2.0",
                "id": PERM_ID,
                "method": "session/request_permission",
                "params": {"toolCall": {"kind": "edit"}, "options": OPTIONS},
            }
        )
        reply(i, {"stopReason": "end_turn"})
    elif MODE in ("bad-jsonrpc", "bad-method"):
        message = {
            "jsonrpc": "1.0" if MODE == "bad-jsonrpc" else "2.0",
            "id": i,
            "result": {"stopReason": "end_turn"},
        }
        if MODE == "bad-method":
            message["method"] = None
        out(message)
    elif MODE in ("cancel-eof", "cancel-malformed"):
        while (msg := read()) is not None and msg.get("method") != "session/cancel":
            pass
        if MODE == "cancel-eof":
            os._exit(0)
        sys.stdout.write("not json after cancel\n")
        sys.stdout.flush()
    elif MODE == "permission":
        tool = {"toolCallId": "call_1", "kind": "edit", "locations": [{"path": "/work/a.txt"}]}
        answer = ask_client(
            PERM_ID,
            "session/request_permission",
            {"sessionId": "ses_fake", "toolCall": tool, "options": OPTIONS},
        )
        chunk("outcome=" + json.dumps(answer["result"]["outcome"], sort_keys=True))
        reply(i, {"stopReason": "end_turn"})
    elif MODE == "unknown-request":
        answer = ask_client(77, "fs/read_text_file", {"path": "/x"})
        chunk(f"err={answer['error']['code']}")
        reply(i, {"stopReason": "end_turn"})
    elif MODE in ("cancel", "cancel-permission"):
        while (msg := read()) is not None and msg.get("method") != "session/cancel":
            pass
        stop = "cancelled"
        if MODE == "cancel-permission":
            answer = ask_client(
                PERM_ID,
                "session/request_permission",
                {"sessionId": "ses_fake", "toolCall": {}, "options": OPTIONS},
            )
            stop = (
                "cancelled"
                if answer["result"]["outcome"] == {"outcome": "cancelled"}
                else "end_turn"
            )
        reply(i, {"stopReason": stop})
    elif MODE == "flood":  # notifications without end, until a cancel arrives
        while not select.select([sys.stdin], [], [], 0)[0]:
            chunk("x")
        while (msg := read()) is not None and msg.get("method") != "session/cancel":
            pass
        reply(i, {"stopReason": "cancelled"})
    elif MODE == "deaf":
        time.sleep(300)
    elif MODE == "rpc-error":
        out(
            {
                "jsonrpc": "2.0",
                "id": i,
                "error": {
                    "code": -32603,
                    "message": "boom Bearer abcdefgh12345678",
                    "data": {"errorName": "provider.internal"},
                },
            }
        )
    elif MODE == "malformed":
        sys.stdout.write("this is not json\n")
        sys.stdout.flush()
    elif MODE == "malformed-secret":
        sys.stdout.write("x" * 1995 + "vwa1.literal-secret-value\n")  # straddles the 2000 clip
        sys.stdout.flush()
    elif MODE == "deep":  # valid JSON, nested far past what the recording keeps
        deep = "[" * 200 + "]" * 200
        sys.stdout.write('{"jsonrpc": "2.0", "method": "x/deep", "params": ' + deep + "}\n")
        sys.stdout.flush()
        chunk("after")
        reply(i, {"stopReason": "end_turn"})
    elif MODE == "not-object":
        sys.stdout.write("[1, 2]\n")
        sys.stdout.flush()
    elif MODE == "exit-early":
        sys.stderr.write("agent crashed\n")
        sys.stderr.flush()
        os._exit(3)
    elif MODE == "secrets":
        sys.stderr.write("e" * 1995 + "vwa1.literal-secret-value\n")  # straddles the 2000 clip
        sys.stderr.flush()
        chunk(SECRET_TEXT)
        reply(i, {"stopReason": "end_turn"})
    elif MODE == "big-line":  # over asyncio's default 64 KiB stream limit, under ours
        chunk("y" * 300_000)
        reply(i, {"stopReason": "end_turn"})
    elif MODE == "huge-line":  # over the client's line limit
        sys.stdout.write("z" * (9 * 1024 * 1024) + "\n")
        sys.stdout.flush()


def main() -> None:
    global model
    stdio = (
        {}
        if os.environ.get("FAKE_ACP_CHILD_PIPES", "1") == "1"
        else {"stdin": -3, "stdout": -3, "stderr": -3}
    )
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], **stdio)
    with open(os.environ["FAKE_ACP_PIDS"], "a", encoding="utf-8") as pids:
        pids.write(f"{os.getpid()}\n{child.pid}\n")
    cwd = ""
    while (msg := read()) is not None:
        method, i = msg.get("method"), msg.get("id")
        if method == "initialize":
            if MODE == "silent":
                time.sleep(300)
            version = json.loads(os.environ["FAKE_ACP_VERSION"]) if MODE == "bad-version" else 1
            reply(
                i,
                {
                    "protocolVersion": version,
                    "agentInfo": {"name": "FakeAgent", "version": "9.9.9"},
                    "agentCapabilities": {},
                },
            )
        elif method == "session/new":
            cwd = msg["params"]["cwd"]
            reply(i, {"sessionId": "ses_fake", "configOptions": config_options()})
            if MODE == "deaf-reader":
                time.sleep(300)
        elif method == "session/set_config_option":
            how = os.environ.get("FAKE_ACP_CONFIG", "apply")
            if how == "error":
                out(
                    {
                        "jsonrpc": "2.0",
                        "id": i,
                        "error": {"code": -32602, "message": "model not found"},
                    }
                )
                continue
            if how == "apply":
                model = msg["params"]["value"]
            reply(i, {"configOptions": config_options()})
        elif method == "session/prompt":
            prompt(i, cwd)


main()
