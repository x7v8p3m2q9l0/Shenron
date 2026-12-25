"""Deterministic native-versus-VM differential fuzzing for Shenron.

This is a coverage aid, not a proof of complete Python compatibility.
"""

import argparse
import contextlib
import dis
import io
import random
import signal
import types
from vm.vm import main


class FuzzTimeout(Exception):
    pass


def _timeout(signum, frame):
    raise FuzzTimeout()


signal.signal(signal.SIGALRM, _timeout)


def execute(source, use_vm, random_seed=None):
    output = io.StringIO()
    namespace = {"__name__": "__main__"}
    signal.setitimer(signal.ITIMER_REAL, 2.0)
    try:
        code = compile(source, "<fuzz>", "exec")
        if use_vm:
            code = main(types.FunctionType(code, {}), random_seed=random_seed)
        with contextlib.redirect_stdout(output):
            exec(code, namespace)
        return "ok", output.getvalue()
    except Exception as exc:
        return type(exc).__name__, output.getvalue() + "\n<" + str(exc) + ">"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def expression(rng, depth=0):
    if depth >= 3 or rng.random() < 0.32:
        return rng.choice(["0", "1", "2", "3", "4", "5", "x", "y", "True", "False"])
    kind = rng.choice(["arith", "arith", "compare", "bool", "container", "conditional"])
    if kind == "arith":
        op = rng.choice(["+", "-", "*", "//", "%", "&", "|", "^", "<<", ">>"])
        left = expression(rng, depth + 1)
        right = expression(rng, depth + 1)
        if op in {"//", "%"}:
            right = "(abs(%s) + 1)" % right
        if op in {"<<", ">>"}:
            right = "(abs(%s) %% 4)" % right
        return "(%s %s %s)" % (left, op, right)
    if kind == "compare":
        return "(%s %s %s)" % (
            expression(rng, depth + 1), rng.choice(["<", "<=", ">", ">=", "==", "!="]),
            expression(rng, depth + 1),
        )
    if kind == "bool":
        return "(%s %s %s)" % (
            expression(rng, depth + 1), rng.choice(["and", "or"]),
            expression(rng, depth + 1),
        )
    if kind == "container":
        return rng.choice([
            "[%s, %s]" % (expression(rng, depth + 1), expression(rng, depth + 1)),
            "(%s, %s)" % (expression(rng, depth + 1), expression(rng, depth + 1)),
            "{%s: %s}" % (expression(rng, depth + 1), expression(rng, depth + 1)),
        ])
    return "(%s if %s else %s)" % (
        expression(rng, depth + 1), expression(rng, depth + 1), expression(rng, depth + 1)
    )


def program(rng, index):
    x = rng.randint(1, 5)
    y = rng.randint(1, 4)
    kind = index % 10
    if kind == 0:
        return "x = %d\ny = %d\nprint(%s)" % (x, y, expression(rng))
    if kind == 1:
        return "x = %d\ny = %d\nif %s:\n    print(%s)\nelse:\n    print(%s)" % (
            x, y, expression(rng), expression(rng), expression(rng)
        )
    if kind == 2:
        return "x = %d\ny = %d\ntotal = 0\nfor i in range(%d):\n    total += i * x\nprint(total, y)" % (x, y, rng.randint(0, 6))
    if kind == 3:
        return "x = %d\ny = %d\ni = 0\ntotal = 0\nwhile i < %d:\n    total += i\n    i += 1\nprint(total, x, y)" % (x, y, rng.randint(0, 6))
    if kind == 4:
        return "x = %d\ny = %d\nprint([i * x + y for i in range(%d) if i %% 2 == 0])" % (x, y, rng.randint(0, 6))
    if kind == 5:
        return "x = %d\ny = %d\nprint({i: i * x for i in range(%d)})" % (x, y, rng.randint(0, 6))
    if kind == 6:
        return "x = %d\ny = %d\nprint(list(i * y for i in range(%d)))" % (x, y, rng.randint(0, 6))
    if kind == 7:
        return "x = %d\ny = %d\ndef f(a, b=%d):\n    return a * x + b\nprint(f(%d), f(%d, %d))" % (x, y, y, x, y, x)
    if kind == 8:
        return "x = %d\ny = %d\ntry:\n    print(1 // %d)\nexcept ZeroDivisionError:\n    print('caught')\nfinally:\n    print(x, y)" % (x, y, rng.randint(0, 2))
    return "x = %d\ny = %d\na, *b = [x, y, 8, 9]\nprint(a, b, x + y)" % (x, y)


def opcode_names(code):
    names = set()
    pending = [code]
    while pending:
        current = pending.pop()
        for instruction in dis.get_instructions(current, show_caches=True):
            names.add(instruction.opname)
        pending.extend(
            value for value in current.co_consts
            if isinstance(value, types.CodeType)
        )
    return names


def main_fuzz(count=200, seed=0x5EED):
    if count <= 0:
        raise ValueError("count must be positive")
    rng = random.Random(seed)
    failures = []
    seen_opcodes = set()
    for index in range(count):
        source = program(rng, index)
        seen_opcodes.update(opcode_names(compile(source, "<fuzz>", "exec")))
        native = execute(source, False)
        vm = execute(source, True, seed + index)
        # Exception messages contain implementation-specific VM frames; compare
        # the exception class and successful output exactly.
        same = native[0] == vm[0] and (native[0] != "ok" or native[1] == vm[1])
        if not same:
            failures.append((index, source, native, vm))
            print("FAIL", index, native, vm)
            print(source)
            if len(failures) >= 12:
                break
        elif index % 25 == 0:
            print("passed", index)
    print("SUMMARY cases=%d failures=%d" % (index + 1, len(failures)))
    print("OPCODE_COVERAGE %d/%d" % (len(seen_opcodes), len(dis.opmap)))
    print("UNSEEN_OPCODES %s" % " ".join(sorted(set(dis.opmap) - seen_opcodes)))
    return failures


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--seed", type=lambda value: int(value, 0), default=0x5EED)
    args = parser.parse_args()
    failures = main_fuzz(args.count, args.seed)
    raise SystemExit(1 if failures else 0)
