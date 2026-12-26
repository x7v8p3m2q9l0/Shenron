"""Generate standalone programs backed by the Shenron bytecode VM.

The runtime lives in ``runtime.py`` and is embedded in the generated source.
That keeps generated files usable on their own while allowing the VM to execute
code objects instead of falling back to ``exec`` on the original program.
"""

import ast
import dis
import io
import marshal
import os
import random
import sys
import tokenize
import types

import utils.native_runtime as native_runtime
import utils.native_shim as native_shim


# ---- helpers --------------------------------------------------------------
def remove_comments(source: str) -> str:
    """Remove Python comments without changing the remaining tokens."""
    out = []
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    for tok in tokens:
        if tok.type != tokenize.COMMENT:
            out.append(tok)
    return tokenize.untokenize(out)


def var_con_cak():
    return "".join(
        random.choices(
            [
                chr(i)
                for i in range(44032, 55204)
                if chr(i).isprintable() and chr(i).isidentifier()
            ],
            k=11,
        )
    )


def serialize_const(c):
    """Return a Python expression which reconstructs a constant value.

    In particular, nested containers must contain expressions, not the repr of
    those expressions.  Code objects retain their metadata but have executable
    CPython bytecode removed; the custom ISA bundle carries their instructions.
    """
    if isinstance(c, types.CodeType):
        return "marshal.loads(%r)" % marshal.dumps(_strip_python_bytecode(c))
    if isinstance(c, (bytes, bytearray)):
        return repr(bytes(c))
    if isinstance(c, tuple):
        inner = ", ".join(serialize_const(value) for value in c)
        if len(c) == 1:
            inner += ","
        return "(%s)" % inner
    if isinstance(c, list):
        return "[%s]" % ", ".join(serialize_const(value) for value in c)
    if isinstance(c, dict):
        return "{%s}" % ", ".join(
            "%s: %s" % (serialize_const(key), serialize_const(value))
            for key, value in c.items()
        )
    if isinstance(c, (set, frozenset)):
        values = ", ".join(serialize_const(value) for value in c)
        if isinstance(c, frozenset):
            return "frozenset((%s))" % values
        return "{%s}" % values if values else "set()"
    if isinstance(c, (str, int, float, complex, bool, type(None), type(Ellipsis))):
        return repr(c)
    if isinstance(c, type) and c.__module__ == "builtins":
        return "__import__('builtins').%s" % c.__name__
    if isinstance(c, types.BuiltinFunctionType) and c.__module__ == "builtins":
        return "__import__('builtins').%s" % c.__name__
    # Preserve the old fallback for objects which have a useful repr.  The VM
    # itself primarily serializes code objects, so this is not on its hot path.
    return repr(c)


def code_to_vm_instrs(code_obj, seed=None):
    """Return a custom ISA stream and metadata for older callers."""
    if isinstance(code_obj, types.FunctionType):
        code_obj = code_obj.__code__
    if not isinstance(code_obj, types.CodeType):
        raise TypeError("expected a function or code object")

    _, bundle = _make_isa(code_obj, seed)
    _, instructions, _, _ = bundle[0]
    return (
        instructions,
        code_obj.co_consts,
        code_obj.co_names,
        code_obj.co_varnames,
        {instruction[0] for instruction in instructions},
    )


_ISA_JUMP_OPS = {"FOR_ITER", "SEND"} | {
    name for name in dis.opmap if "JUMP" in name
}


def _instructions_for_isa(code):
    try:
        return list(dis.get_instructions(code, show_caches=True))
    except TypeError:
        return list(dis.get_instructions(code))


_ISA_NAME_OPS = {
    "LOAD_NAME", "STORE_NAME", "DELETE_NAME", "LOAD_GLOBAL",
    "STORE_GLOBAL", "DELETE_GLOBAL", "LOAD_ATTR", "STORE_ATTR",
    "DELETE_ATTR", "LOAD_METHOD", "IMPORT_NAME", "IMPORT_FROM",
    "LOAD_SUPER_ATTR", "LOAD_SUPER_METHOD", "LOAD_ZERO_SUPER_ATTR",
    "LOAD_ZERO_SUPER_METHOD", "LOAD_SPECIAL", "LOAD_FROM_DICT_OR_DEREF",
    "LOAD_FROM_DICT_OR_GLOBALS",
}
_ISA_LOCAL_OPS = {
    "LOAD_FAST", "STORE_FAST", "DELETE_FAST", "LOAD_FAST_BORROW",
    "LOAD_FAST_CHECK", "LOAD_FAST_AND_CLEAR", "STORE_FAST_MAYBE_NULL",
    "LOAD_FAST_LOAD_FAST", "LOAD_FAST_BORROW_LOAD_FAST_BORROW",
    "STORE_FAST_LOAD_FAST", "STORE_FAST_STORE_FAST",
}
_ISA_CELL_OPS = {
    "LOAD_CLOSURE", "LOAD_DEREF", "STORE_DEREF", "DELETE_DEREF",
    "LOAD_CLASSDEREF", "MAKE_CELL",
}


def _jump_operand(name):
    direction = "backward" if "BACKWARD" in name else "forward"
    if name == "FOR_ITER":
        return ("for_iter", ("jump", direction), 2 if sys.version_info >= (3, 15) else 1)
    if name == "SEND":
        return ("send", 3 if sys.version_info >= (3, 15) else 2)
    if name in {"JUMP_IF_FALSE_OR_POP", "JUMP_IF_TRUE_OR_POP", "JUMP_IF_FALSE", "JUMP_IF_TRUE"}:
        return ("keep", "false" if "FALSE" in name else "true", direction)
    if name.startswith("POP_JUMP"):
        if "IF_NOT_NONE" in name:
            condition = "not_none"
        elif "IF_NONE" in name:
            condition = "none"
        elif "IF_FALSE" in name:
            condition = "false"
        else:
            condition = "true"
        return ("pop", condition, direction)
    return ("jump", direction)


def _semantic_operand(code_obj, instruction, path):
    """Translate CPython's packed operands into build-independent values."""
    name = instruction.opname
    arg = instruction.arg or 0
    if name in _ISA_JUMP_OPS:
        return _jump_operand(name)
    if name == "GET_ITER":
        return (2 if sys.version_info >= (3, 15) else 1,
                bool(sys.version_info >= (3, 15) and arg == 3))
    if name == "POP_ITER":
        return (2 if sys.version_info >= (3, 15) else 1,)
    if name == "END_SEND":
        return ("end_send", 3 if sys.version_info >= (3, 15) else 2)
    if name == "CLEANUP_THROW":
        return ("cleanup_throw", 3 if sys.version_info >= (3, 15) else 2)
    if name == "LOAD_GLOBAL":
        return (
            instruction.argval,
            bool(arg & 1) if sys.version_info >= (3, 11) else False,
            sys.version_info < (3, 13),
        )
    if name == "LOAD_ATTR":
        return (instruction.argval, bool(arg & 1) if sys.version_info >= (3, 13) else False)
    if name in {"LOAD_SUPER_ATTR", "LOAD_SUPER_METHOD", "LOAD_ZERO_SUPER_ATTR", "LOAD_ZERO_SUPER_METHOD"}:
        return (instruction.argval, bool(arg & 1), bool(arg & 2))
    if name == "LOAD_SPECIAL":
        return dis._special_method_names[arg]
    if name in _ISA_NAME_OPS:
        return instruction.argval
    if sys.version_info >= (3, 13) and name in {"LOAD_FAST", "LOAD_FAST_BORROW", "LOAD_FAST_CHECK"}:
        value_name = instruction.argval
        return (value_name, value_name in code_obj.co_cellvars or value_name in code_obj.co_freevars)
    if sys.version_info >= (3, 13) and name in {"LOAD_FAST_LOAD_FAST", "LOAD_FAST_BORROW_LOAD_FAST_BORROW"}:
        return tuple(
            (value_name, value_name in code_obj.co_cellvars or value_name in code_obj.co_freevars)
            for value_name in instruction.argval
        )
    if name in _ISA_LOCAL_OPS or name in _ISA_CELL_OPS:
        return instruction.argval
    if name == "KW_NAMES":
        return code_obj.co_consts[arg]
    if name == "LOAD_CONST":
        value = code_obj.co_consts[arg]
        if isinstance(value, types.CodeType):
            return ("code", path + (arg,))
        return ("constant", arg)
    if name == "LOAD_SMALL_INT":
        return ("value", instruction.argval if instruction.argval is not None else arg)
    if name == "LOAD_COMMON_CONSTANT":
        # 3.14's Instruction.argval still contains the numeric index;
        # 3.15 resolves it to the object.  The table is authoritative on both.
        constants = getattr(dis, "_common_constants", ())
        value = constants[arg] if arg < len(constants) else instruction.argval
        return ("value", value)
    if name == "RETURN_CONST":
        return ("index", arg)
    if name == "BINARY_OP":
        operation, symbol = dis._nb_ops[arg]
        return (symbol.rstrip("="), operation.startswith("NB_INPLACE_"))
    if name == "COMPARE_OP":
        if sys.version_info >= (3, 13):
            return (instruction.argval, bool(arg & 16))
        return dis.cmp_op[arg]
    if name == "MAKE_FUNCTION":
        if sys.version_info >= (3, 13):
            return ("new",)
        return tuple(bool(arg & bit) for bit in (1, 2, 4, 8))
    if name == "FORMAT_VALUE":
        return (arg & 3, bool(arg & 4))
    if name == "UNPACK_EX":
        return (arg & 0xFF, arg >> 8)
    if name == "CALL_FUNCTION_EX":
        # 3.14+ always has a kwargs slot; PUSH_NULL represents no mapping.
        return True if sys.version_info >= (3, 14) else bool(arg & 1)
    if name in {"IS_OP", "CONTAINS_OP"}:
        return bool(arg)
    return None


def _make_isa(code, seed=None):
    """Create a fresh opcode mapping and a nested custom instruction bundle."""
    rng = random.Random(seed) if seed is not None else random.Random()
    names = sorted(dis.opmap)
    # Keep every opcode outside CPython's one-byte opcode space.  The IDs are
    # intentionally regenerated for each generated build unless a seed is
    # explicitly supplied for reproducible tests.
    opcode_ids = rng.sample(range(1 << 16, 1 << 31), len(names))
    opcode_for_name = dict(zip(names, opcode_ids))
    mapping = [(opcode_for_name[name], name) for name in names]
    bundle = []

    def visit(code_obj, path):
        raw_instructions = _instructions_for_isa(code_obj)
        try:
            raw_exceptions = list(dis._parse_exception_table(code_obj))
        except (AttributeError, TypeError, ValueError):
            raw_exceptions = []

        # Use fresh, monotonically increasing program counters rather than
        # CPython byte offsets.  Exception ranges use the same coordinate
        # system as instructions and jump targets.
        base = rng.randint(1, 1000000)
        stride = rng.randint(1, 1000)
        offset_map = {
            instruction.offset: base + index * stride
            for index, instruction in enumerate(raw_instructions)
        }
        end_offset = base + len(raw_instructions) * stride
        raw_offsets = sorted(offset_map)

        def custom_offset(offset):
            if offset in offset_map:
                return offset_map[offset]
            for raw_offset in raw_offsets:
                if raw_offset >= offset:
                    return offset_map[raw_offset]
            return end_offset

        instructions = []
        for instruction in raw_instructions:
            name = instruction.opname
            if name not in opcode_for_name:
                raise NotImplementedError("ISA has no mapping for %s" % name)
            argval = custom_offset(instruction.argval) if name in _ISA_JUMP_OPS else None
            positions = getattr(instruction, "positions", None)
            lineno = getattr(positions, "lineno", None)
            instructions.append(
                (
                    opcode_for_name[name],
                    instruction.arg or 0,
                    argval,
                    offset_map[instruction.offset],
                    lineno,
                    _semantic_operand(code_obj, instruction, path),
                )
            )
        exceptions = [
            (
                custom_offset(entry.start),
                custom_offset(entry.end),
                custom_offset(entry.target),
                entry.depth,
                bool(entry.lasti),
            )
            for entry in raw_exceptions
        ]
        bundle.append((path, instructions, exceptions, end_offset))
        for index, value in enumerate(code_obj.co_consts):
            if isinstance(value, types.CodeType):
                visit(value, path + (index,))

    visit(code, ())
    return mapping, bundle


def _strip_python_bytecode(code):
    """Keep code metadata/constants but remove executable Python bytecode."""
    consts = tuple(
        _strip_python_bytecode(value)
        if isinstance(value, types.CodeType)
        else value
        for value in code.co_consts
    )
    return code.replace(
        co_code=b"",
        co_exceptiontable=b"",
        co_consts=consts,
    )


def _make_isa_aliases(seed=None):
    rng = random.Random(seed) if seed is not None else random.Random()
    aliases = {}
    for name in sorted(dis.opmap):
        alias = "sh_%012x" % rng.getrandbits(48)
        while alias in aliases.values():
            alias = "sh_%012x" % rng.getrandbits(48)
        aliases[name] = alias
    return aliases


def _runtime_source(aliases=None):
    path = os.path.join(os.path.dirname(__file__), "runtime.py")
    with open(path, "r", encoding="utf-8") as handle:
        source = handle.read()
    # Raw-code compatibility is deliberately outside generated artifacts.
    start = source.find("                # LEGACY_RUNTIME_START\n")
    end = source.find("                # LEGACY_RUNTIME_END\n", start)
    if start >= 0 and end >= 0:
        source = source[:start] + source[end + len("                # LEGACY_RUNTIME_END\n"):]
    if aliases:
        tokens = []
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.STRING:
                try:
                    value = ast.literal_eval(token.string)
                except (SyntaxError, ValueError):
                    value = None
                if isinstance(value, str) and value in aliases:
                    token = token._replace(string=repr(aliases[value]))
            tokens.append(token)
        source = tokenize.untokenize(tokens)
    return source


# ---- main generator -------------------------------------------------------
def main(
    func,
    random_opcodes=False,
    random_seed: int | None = None,
    random_opcodes_count: int = 2,
    debug=False,
    native=True,
    page_size=256,
    cache_pages=4,
    library_data=None,
    key_material=None,
):
    """Build a standalone source file which executes ``func``'s code in the VM.

    ``random_opcodes`` and ``random_opcodes_count`` remain accepted for API
    compatibility.  The generic runtime does not need dummy opcode handlers;
    avoiding them also avoids executing unrelated, potentially unsafe opcode
    snippets during generation.

    When ``page_size`` is positive the ISA bundle is split into two-layer
    encrypted pages that the runtime decrypts lazily.  ``native``/``library_data``
    control the compiled shim; when no library is available the runtime falls
    back to its pure-Python implementation.
    """
    code = func.__code__ if hasattr(func, "__code__") else func
    if not isinstance(code, types.CodeType):
        raise TypeError("main() expects a function or code object")
    if random_seed is not None:
        random.seed(random_seed)

    marshal_name = var_con_cak()
    code_name = var_con_cak()
    vm_name = var_con_cak()
    isa_name = var_con_cak()
    bundle_name = var_con_cak()
    code_refs_name = var_con_cak()
    atexit_name = var_con_cak()
    mapping, bundle = _make_isa(code, random_seed)
    aliases = _make_isa_aliases(random_seed)
    mapping = [(opcode, aliases[name]) for opcode, name in mapping]
    code_bytes = marshal.dumps(_strip_python_bytecode(code))
    runtime = native_shim.runtime_source() + "\n\n" + _runtime_source(aliases)

    if page_size and page_size > 0:
        if library_data is None and native:
            library_data = native_shim.compile_native_library()
        if key_material is None:
            rng = (
                random.Random(random_seed)
                if random_seed is not None
                else random.Random()
            )
            key1, key2, nonce = native_shim.generate_key_material(rng)
            key_material = native_shim.pack_key_material(key1, key2, nonce, rng)
        else:
            key1, key2, nonce = native_runtime.unpack_key_material(key_material)
        shim = native_runtime.Shim(library_data)
        encrypted = native_shim.encrypt_bundle(
            bundle, shim.crypt, key1, key2, nonce, page_size
        )
        return runtime + f"""

import marshal as {marshal_name}
{code_name} = {marshal_name}.loads({code_bytes!r})
{isa_name} = ISA({mapping!r})
{bundle_name} = {serialize_const(encrypted)}
_shim = Shim({library_data!r})
_k1, _k2, _nonce = unpack_key_material({key_material!r})
{code_refs_name} = make_code_refs({code_name}, {bundle_name}, crypt=_shim.crypt, key1=_k1, key2=_k2, nonce=_nonce, cache_pages={int(cache_pages)})
{vm_name} = VM(debug={bool(debug)!r}, isa={isa_name}, code_refs={code_refs_name})
import atexit as {atexit_name}
{atexit_name}.register({vm_name}.close)
{vm_name}.run({code_refs_name}[()], globals())
"""

    return runtime + f"""

import marshal as {marshal_name}
{code_name} = {marshal_name}.loads({code_bytes!r})
{isa_name} = ISA({mapping!r})
{bundle_name} = {serialize_const(bundle)}
{code_refs_name} = make_code_refs({code_name}, {bundle_name})
{vm_name} = VM(debug={bool(debug)!r}, isa={isa_name}, code_refs={code_refs_name})
import atexit as {atexit_name}
{atexit_name}.register({vm_name}.close)
{vm_name}.run({code_refs_name}[()], globals())
"""


if __name__ == "__main__":
    # A small module-level smoke test when this file is run directly.
    source = 'print("Hello from the VM")'
    compiled = compile(source, "<vm.py>", "exec")
    function = types.FunctionType(compiled, {})
    with open("shenron_vm.py", "w", encoding="utf-8") as handle:
        handle.write(main(function))
