import ast
import contextlib
import dis
import io
import marshal
from pathlib import Path
import sys
import types
import unittest

from vm.vm import main, serialize_const


ROOT = Path(__file__).resolve().parents[1]


def run_native(source):
    namespace = {"__name__": "__main__"}
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        exec(compile(source, "<native>", "exec"), namespace)
    return output.getvalue()


def run_vm(source):
    code = compile(source, "<vm-test>", "exec")
    generated = main(types.FunctionType(code, {}))
    namespace = {"__name__": "__main__"}
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        exec(generated, namespace)
    return output.getvalue(), generated


class VMTests(unittest.TestCase):
    def assert_same_output(self, source):
        expected = run_native(source)
        actual, _ = run_vm(source)
        self.assertEqual(expected, actual)

    def test_bundled_example(self):
        self.assert_same_output((ROOT / "example.py").read_text(encoding="utf-8"))

    def test_import_name_and_flags(self):
        self.assert_same_output(
            """\
import math
import os.path as path
from math import sqrt
from math import *
print(math.sqrt(9), path.basename('/a/b'), sqrt(16))
print(pi > 3)
"""
        )

    def test_functions_loops_and_comprehensions(self):
        self.assert_same_output(
            """\
def fact(n):
    if n <= 1:
        return 1
    return n * fact(n - 1)

total = 0
for i in range(5):
    total += i
print(fact(5), total)
print([i * i for i in range(4)])
print({i: i * i for i in range(3)})
print(list(i for i in range(3)))
print([i for i in range(0)])
print({i: i for i in range(0)})

def collect(*args, **kwargs):
    return args, kwargs

positional = (1, 2)
keywords = {"scale": 3}
print(collect(*positional, **keywords))
print(collect(*positional))
"""
        )

    def test_closures_classes_and_super(self):
        self.assert_same_output(
            """\
def outer(x):
    def inner(y):
        return x + y
    return inner

class A:
    x = 2
    def __init__(self, value):
        self.value = value
    def get(self):
        return self.value + self.x

class B(A):
    def get(self):
        return super().get() * 2

print(outer(10)(2))
print(B(3).get())
"""
        )

    def test_exceptions_and_context_managers(self):
        self.assert_same_output(
            """\
class Context:
    def __enter__(self):
        return 42
    def __exit__(self, *args):
        print("exit", type(args[1]).__name__)
        return True

try:
    1 / 0
except ZeroDivisionError as error:
    print("caught", type(error).__name__)
finally:
    print("finally")

with Context():
    1 / 0
print("after")
"""
        )

    def test_generator_send_and_yield_from(self):
        self.assert_same_output(
            """\
def inner():
    yield 1
    yield 2

def outer():
    yield from inner()

def receiver():
    value = yield 1
    yield value

g = receiver()
print(next(g), g.send(4))
print(list(outer()))
"""
        )

    def test_coroutines_and_async_iteration(self):
        self.assert_same_output(
            """\
import asyncio

async def value():
    await asyncio.sleep(0)
    return 3

async def generate():
    yield 1
    yield 2

async def main():
    print(await value())
    async for item in generate():
        print(item)

asyncio.run(main())
"""
        )

    def test_yield_from_throw_and_close(self):
        self.assert_same_output(
            """\
def inner():
    try:
        yield 1
    except ValueError as error:
        yield "inner", str(error)
    finally:
        print("inner finally")

def outer():
    try:
        yield from inner()
    finally:
        print("outer finally")

generator = outer()
print(next(generator))
print(generator.throw(ValueError, "bad"))
print(generator.close())
"""
        )

    def test_generator_close_ignored(self):
        self.assert_same_output(
            """\
def generate():
    try:
        yield 1
    finally:
        yield 2

generator = generate()
print(next(generator))
try:
    generator.close()
except RuntimeError as error:
    print(str(error), generator.gi_frame is not None)
"""
        )

    def test_async_generator_await_and_close(self):
        self.assert_same_output(
            """\
import asyncio

async def generate():
    try:
        await asyncio.sleep(0)
        yield 1
    finally:
        await asyncio.sleep(0)
        print("closed")

async def main():
    generator = generate()
    print(await generator.asend(None))
    print(await generator.aclose())
    print(generator.ag_frame)

asyncio.run(main())
"""
        )

    def test_positional_only_kwargs(self):
        self.assert_same_output(
            """\
def f(a, /, **kwargs):
    return a, kwargs

print(f(1, a=2))
try:
    f(a=1)
except TypeError as error:
    print(str(error))
try:
    f()
except TypeError as error:
    print(str(error))
"""
        )

    def test_generated_source_is_standalone(self):
        _, generated = run_vm("print('standalone')")
        self.assertNotIn("from vm", generated)
        self.assertNotIn("import vm", generated)

    def test_nested_constant_serialization(self):
        value = ("a", (1, 2), [3, "x"])
        expression = serialize_const(value)
        self.assertEqual(eval(expression, {"marshal": marshal}), value)

    def test_each_build_has_a_different_isa(self):
        code = compile("value = 1\nprint(value)", "<isa>", "exec")
        first = main(types.FunctionType(code, {}), random_seed=1)
        second = main(types.FunctionType(code, {}), random_seed=2)
        first_mapping = first.split(" = ISA(", 1)[1].split("))\\n", 1)[0]
        second_mapping = second.split(" = ISA(", 1)[1].split("))\\n", 1)[0]
        self.assertNotEqual(first_mapping, second_mapping)
        self.assertNotEqual(first, second)
        self.assert_same_output("print(6 * 7)")

    def test_generated_artifact_uses_only_custom_isa(self):
        source = "def f(x):\n    return x + 1\nprint(f(2))"
        _, generated = run_vm(source)
        self.assertNotIn("import dis", generated)
        self.assertNotIn("from vm", generated)
        string_constants = {
            node.value
            for node in ast.walk(ast.parse(generated))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        self.assertTrue(set(dis.opmap).isdisjoint(string_constants))

        namespace = {"__name__": "__main__"}
        with contextlib.redirect_stdout(io.StringIO()):
            exec(generated, namespace)
        references = next(
            value for value in namespace.values()
            if isinstance(value, dict)
            and () in value
            and hasattr(value[()], "instructions")
        )
        root = references[()]
        self.assertTrue(root.custom)
        self.assertEqual(root.code.co_code, b"")
        self.assertEqual(root.code.co_exceptiontable, b"")
        self.assertTrue(root.instructions)
        self.assertTrue(all(item.opcode >= (1 << 16) for item in root.instructions))
        for value in root.code.co_consts:
            if isinstance(value, types.CodeType):
                self.assertEqual(value.co_code, b"")
                self.assertEqual(value.co_exceptiontable, b"")

    @unittest.skipIf(sys.version_info < (3, 11), "requires exception groups")
    def test_exception_groups(self):
        self.assert_same_output(
            """\
try:
    try:
        raise ExceptionGroup("g", [ValueError("v"), TypeError("t")])
    except* ValueError as matched:
        print("matched", [str(exc) for exc in matched.exceptions])
except ExceptionGroup as remaining:
    print("remaining", [type(exc).__name__ for exc in remaining.exceptions])
"""
        )

    def test_large_custom_operands(self):
        source = "\n".join("v%d = %d" % (i, i) for i in range(300))
        source += "\nprint(v0 + v299)"
        self.assert_same_output(source)

    def test_duplicate_keyword_merge(self):
        self.assert_same_output(
            """\
def f(**kwargs):
    print(kwargs)
values = {"a": 1}
try:
    f(**values, **values)
except TypeError as error:
    print(type(error).__name__, str(error))
"""
        )

    def test_generator_throw_close_and_metadata(self):
        self.assert_same_output(
            """\
def generate():
    try:
        value = yield 1
        yield value
    except ValueError as error:
        yield "caught", str(error)
    finally:
        print("finally")

generator = generate()
print(next(generator), generator.gi_running)
print(generator.gi_code.co_name, generator.gi_frame.f_code.co_name)
print(generator.throw(ValueError, "bad"))
print(generator.close())
try:
    next(generator)
except StopIteration:
    print("stopped")
"""
        )

    def test_generator_stop_iteration(self):
        self.assert_same_output(
            """\
def generate():
    yield 1
    raise StopIteration("unexpected")

generator = generate()
print(next(generator))
try:
    next(generator)
except RuntimeError as error:
    print(type(error).__name__, str(error))
"""
        )

    @unittest.skipIf(sys.version_info < (3, 14), "requires template strings")
    def test_template_strings(self):
        self.assert_same_output(
            """\
name = "world"
values = [1, "x"]
print(t"hello {name}")
print(t"{name!r} {name!s} {name!a}")
print(t"{name:>10} {values[0]:04d}")
print(t"literal")
print(t"{name}{values[1]}!")
print(t"hello {name}".values)
"""
        )

    @unittest.skipIf(sys.version_info < (3, 13), "requires type parameter syntax")
    def test_type_parameters_and_lazy_aliases(self):
        self.assert_same_output(
            """\
calls = []
def make_bound():
    calls.append("bound")
    return int
def make_value():
    calls.append("value")
    return list[int]
def identity[T: make_bound()](value: T) -> T:
    return value
type Alias = make_value()
print("defined", calls)
T = identity.__type_params__[0]
print(identity(3), T.__bound__, calls)
print(Alias.__value__, calls)
print(Alias.__value__, calls)
"""
        )

    @unittest.skipIf(sys.version_info < (3, 14), "requires lazy typing attributes")
    def test_lazy_typing_attributes_and_defaults(self):
        self.assert_same_output(
            """\
calls = []
def make_default():
    calls.append("default")
    return int
def f[T=make_default()](): pass
T = f.__type_params__[0]
print("defined", calls, T.has_default(), calls)
print(getattr(T, "__default__"), calls)
print(T.__default__, calls)
print(callable(T.evaluate_default), calls)
"""
        )


if __name__ == "__main__":
    unittest.main()
