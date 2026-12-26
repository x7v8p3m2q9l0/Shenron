"""Standalone bytecode runtime used by :mod:`vm.vm`.

This file is embedded in generated programs.  Keep it self-contained: the
output of ``vm.vm.main`` must not need the Shenron package at run time.
"""

import builtins
import collections.abc
import marshal
import operator
import struct
import sys
import types


class _Null:
    __slots__ = ()


_NULL = _Null()
_UNINITIALIZED = _Null()


class _Return(BaseException):
    def __init__(self, value):
        self.value = value


class _Yield(BaseException):
    def __init__(self, value):
        self.value = value


class _GeneratorCreated(BaseException):
    """Signal the end of a generator/coroutine creation prologue."""


class _Positions:
    __slots__ = ("lineno",)

    def __init__(self, lineno):
        self.lineno = lineno


def _c_get(mapping, key):
    """Mapping lookup through PyObject_GetItem, with a Python fallback."""
    try:
        return c_get(mapping, key)
    except NameError:
        return mapping[key]


def _c_builtin(name):
    """Resolve a builtin without a Python-level builtins attribute lookup."""
    return _c_get(builtins.__dict__, name)


def _c_call(function, args, kwargs):
    """Invoke a callable through PyObject_Call, with a Python fallback."""
    try:
        return c_call(function, args, kwargs)
    except NameError:
        return function(*args, **kwargs or {})


class ISAInstruction:
    """An instruction in the per-build ISA, not a CPython opcode."""

    __slots__ = ("opcode", "arg", "argval", "offset", "positions", "operand")

    def __init__(self, opcode, arg, argval, offset, lineno, operand=None):
        self.opcode = opcode
        self.arg = arg
        self.argval = argval
        self.offset = offset
        self.positions = _Positions(lineno)
        self.operand = operand

    @property
    def opname(self):
        # Keep a useful label for diagnostics; dispatch uses ``opcode`` and
        # the per-build ISA table rather than this name.
        return "ISA_%d" % self.opcode


class ExceptionEntry:
    __slots__ = ("start", "end", "target", "depth", "lasti")

    def __init__(self, start, end, target, depth, lasti):
        self.start = start
        self.end = end
        self.target = target
        self.depth = depth
        self.lasti = lasti


class ISA:
    def __init__(self, mapping):
        self.to_name = {int(opcode): name for opcode, name in mapping}
        self.to_opcode = {name: int(opcode) for opcode, name in mapping}

    def decode(self, opcode):
        try:
            return self.to_name[opcode]
        except KeyError:
            raise ValueError("unknown per-build ISA opcode %r" % opcode)


class CodeRef:
    """Code metadata plus an optional per-build instruction stream.

    When ``pages`` is supplied the instruction stream is encrypted and
    decrypted lazily, one page at a time; otherwise ``instructions`` is the
    plaintext build bundle.
    """

    def __init__(self, code, instructions=None, exception_table=None, path=(), end_offset=None, pages=None):
        self.code = code
        self.path = tuple(path)
        self.pages = pages
        if pages is not None:
            self.instructions = LazyInstructions(pages)
            self.exception_table = pages.exception_table
            self.end_offset = pages.end_offset
            self.custom = True
            return
        self.end_offset = end_offset
        if instructions is None:
            raise TypeError("a custom ISA instruction stream is required")
        instructions = [ISAInstruction(*item) for item in instructions]
        exception_table = [ExceptionEntry(*item) for item in exception_table]
        self.custom = True
        self.instructions = instructions
        self.exception_table = exception_table
        if self.end_offset is None:
            self.end_offset = (
                instructions[-1].offset + 1 if instructions else 0
            )

    def __getattr__(self, name):
        return getattr(self.code, name)


def _wipe_buffer(buffer):
    for index in range(len(buffer)):
        buffer[index] = 0


class EncryptedPageSet:
    """Encrypted instruction pages for one code object.

    Pages are decrypted on first touch and held in a small LRU cache.  The
    decrypted byte buffers are wiped immediately after parsing; evicted pages
    are dropped so their plaintext instruction objects are not retained
    indefinitely.  ``meta`` is decrypted once at construction because the
    exception table and page boundaries are needed to resolve jumps.
    """

    def __init__(self, crypt, key1, key2, nonce, meta_blob, page_blobs, cache_pages=4):
        self._crypt = crypt
        self._key1 = bytearray(key1)
        self._key2 = bytearray(key2)
        self._nonce = bytearray(nonce)
        self._meta_blob = bytearray(meta_blob)
        self._page_blobs = [bytearray(blob) for blob in page_blobs]
        self._cache = collections.OrderedDict()
        self._cache_pages = max(1, int(cache_pages))
        self._offsets = {}
        (
            self.exception_table,
            self.end_offset,
            self.page_starts,
            self.page_ends,
            self.page_sizes,
        ) = self._decrypt_meta()
        self.page_starts = list(self.page_starts)
        self.page_ends = list(self.page_ends)
        self.page_sizes = list(self.page_sizes)
        self.total = sum(self.page_sizes)
        self._cumulative = []
        running = 0
        for size in self.page_sizes:
            self._cumulative.append(running)
            running += size

    def _nonce_for(self, index):
        return self._nonce[:8] + int(index).to_bytes(4, "little")

    def _decrypt_meta(self):
        buffer = bytearray(self._meta_blob)
        self._crypt(buffer, self._key1, self._key2, self._nonce_for(0xFFFFFFFF), True)
        try:
            value = marshal.loads(bytes(buffer))
        finally:
            _wipe_buffer(buffer)
        exceptions = [ExceptionEntry(*item) for item in value[0]]
        return exceptions, value[1], value[2], value[3], value[4]

    def _decrypt_page(self, index):
        buffer = bytearray(self._page_blobs[index])
        self._crypt(buffer, self._key1, self._key2, self._nonce_for(index), True)
        try:
            items = marshal.loads(bytes(buffer))
        finally:
            _wipe_buffer(buffer)
        page = [ISAInstruction(*item) for item in items]
        base = self._cumulative[index]
        for offset, instruction in enumerate(page):
            self._offsets[instruction.offset] = base + offset
        return page

    def _ensure_page(self, index):
        page = self._cache.get(index)
        if page is not None:
            self._cache.move_to_end(index)
            return page
        page = self._decrypt_page(index)
        self._cache[index] = page
        while len(self._cache) > self._cache_pages:
            self._cache.popitem(last=False)
        return page

    def page_index_for_position(self, position):
        lo, hi = 0, len(self._cumulative) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self._cumulative[mid] <= position:
                lo = mid
            else:
                hi = mid - 1
        return lo

    def instruction_at(self, position):
        index = self.page_index_for_position(position)
        return self._ensure_page(index)[position - self._cumulative[index]]

    def page_index_for_offset(self, target):
        lo, hi = 0, len(self.page_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.page_starts[mid] <= target:
                lo = mid
            else:
                hi = mid - 1
        if self.page_starts[lo] <= target <= self.page_ends[lo]:
            return lo
        return None

    def pc_for_offset(self, target, default=None):
        if target == self.end_offset:
            return self.total
        if target in self._offsets:
            return self._offsets[target]
        index = self.page_index_for_offset(target)
        if index is not None:
            self._ensure_page(index)
            if target in self._offsets:
                return self._offsets[target]
        for index in range(len(self._page_blobs)):
            self._ensure_page(index)
            if target in self._offsets:
                return self._offsets[target]
        return default

    def contains_offset(self, target):
        return self.pc_for_offset(target, None) is not None

    def wipe(self):
        """Drop cached plaintext and zero keys and ciphertext buffers."""
        self._cache.clear()
        self._offsets.clear()
        buffers = [self._key1, self._key2, self._nonce, self._meta_blob]
        buffers.extend(self._page_blobs)
        for buffer in buffers:
            _wipe_buffer(buffer)


class LazyInstructions:
    """List-like view over lazily decrypted instruction pages."""

    __slots__ = ("_pages",)

    def __init__(self, pages):
        self._pages = pages

    def __len__(self):
        return self._pages.total

    def __getitem__(self, index):
        if index < 0:
            index += self._pages.total
        if index < 0 or index >= self._pages.total:
            raise IndexError("instruction index out of range")
        return self._pages.instruction_at(index)

    def __iter__(self):
        for index in range(self._pages.total):
            yield self._pages.instruction_at(index)

    def __bool__(self):
        return self._pages.total > 0


class LazyOffsetMap:
    """Offset-to-program-counter mapping that decrypts pages on demand."""

    __slots__ = ("_pages",)

    def __init__(self, pages):
        self._pages = pages

    def __contains__(self, target):
        return self._pages.contains_offset(target)

    def __getitem__(self, target):
        value = self._pages.pc_for_offset(target, None)
        if value is None:
            raise KeyError(target)
        return value

    def get(self, target, default=None):
        return self._pages.pc_for_offset(target, default)


def make_code_refs(root_code, bundle, crypt=None, key1=None, key2=None, nonce=None, cache_pages=4):
    """Rebuild code references from a plaintext or encrypted build bundle."""
    if crypt is None:
        entries = {}
        for entry in bundle:
            if len(entry) == 3:
                path, instructions, exceptions = entry
                end_offset = None
            else:
                path, instructions, exceptions, end_offset = entry
            entries[tuple(path)] = (instructions, exceptions, end_offset)
        refs = {}

        def visit(code, path):
            instructions, exceptions, end_offset = entries[path]
            refs[path] = CodeRef(code, instructions, exceptions, path, end_offset)
            for index, value in enumerate(code.co_consts):
                if isinstance(value, types.CodeType):
                    visit(value, path + (index,))

        visit(root_code, ())
        return refs

    page_sets = {}
    for path, (meta_blob, page_blobs) in bundle.items():
        page_sets[tuple(path)] = EncryptedPageSet(
            crypt, key1, key2, nonce, meta_blob, page_blobs, cache_pages
        )
    refs = {}

    def visit_encrypted(code, path):
        refs[path] = CodeRef(code, pages=page_sets[path])
        for index, value in enumerate(code.co_consts):
            if isinstance(value, types.CodeType):
                visit_encrypted(value, path + (index,))

    visit_encrypted(root_code, ())
    return refs


def _instruction_name(frame, instruction):
    if isinstance(instruction, ISAInstruction):
        return frame.vm.isa.decode(instruction.opcode)
    return instruction.opname


def _condition_matches(condition, value):
    if condition == "false":
        return not value
    if condition == "true":
        return bool(value)
    if condition == "none":
        return value is None
    if condition == "not_none":
        return value is not None
    raise ValueError("unknown custom jump condition %r" % condition)


def _Cell(value=_UNINITIALIZED):
    """Create a real Python cell (required by ``__classcell__``)."""
    def closure():
        return value
    return closure.__closure__[0]


def _cell_get(cell):
    try:
        value = cell.cell_contents
    except (AttributeError, ValueError):
        raise NameError("free variable referenced before assignment")
    if value is _UNINITIALIZED:
        raise NameError("free variable referenced before assignment")
    return value


def _cell_set(cell, value):
    cell.cell_contents = value


_BASE_EXCEPTION_GROUP = getattr(builtins, "BaseExceptionGroup", ())
_EXCEPTION_GROUP = getattr(builtins, "ExceptionGroup", None)


def _is_exception_group(value):
    return isinstance(value, _BASE_EXCEPTION_GROUP)


def _callable_error_name(function):
    name = (
        getattr(function, "__qualname__", None)
        or getattr(function, "__name__", None)
        or type(function).__name__
    )
    module = getattr(function, "__module__", None)
    if module and module != "builtins":
        return "%s.%s" % (module, name)
    return name


def _callable_invocation_name(function):
    name = getattr(function, "__qualname__", None) or getattr(function, "__name__", None)
    if name:
        module = getattr(function, "__module__", None)
        if module and module != "builtins":
            return "%s.%s()" % (module, name)
        return "%s()" % name
    return repr(function)


def _new_exception_group(message, exceptions):
    exceptions = tuple(exceptions)
    if _EXCEPTION_GROUP is not None and all(isinstance(exc, Exception) for exc in exceptions):
        return _EXCEPTION_GROUP(message, exceptions)
    return _BASE_EXCEPTION_GROUP(message, exceptions)


def _same_exception_metadata(left, right):
    return all(
        getattr(left, name, None) is getattr(right, name, None)
        for name in ("__notes__", "__traceback__", "__cause__", "__context__")
    )


def _collect_exception_leaves(group, leaf_ids):
    for exc in group.exceptions:
        if _is_exception_group(exc):
            _collect_exception_leaves(exc, leaf_ids)
        else:
            leaf_ids.add(id(exc))


def _project_exception_group(group, leaf_ids):
    kept = []
    for exc in group.exceptions:
        if _is_exception_group(exc):
            projected = _project_exception_group(exc, leaf_ids)
            if projected is not None:
                kept.append(projected)
        elif id(exc) in leaf_ids:
            kept.append(exc)
    if not kept:
        return None
    if len(kept) == len(group.exceptions):
        return group
    return group.derive(kept)


def _prepare_reraise_star(original, exceptions):
    if not exceptions:
        return None
    if not _is_exception_group(original):
        return next((exc for exc in exceptions if exc is not None), None)

    raised = []
    reraised = []
    for exc in exceptions:
        if exc is None:
            continue
        if _same_exception_metadata(exc, original):
            reraised.append(exc)
        else:
            raised.append(exc)

    projected = None
    if reraised:
        leaf_ids = set()
        for exc in reraised:
            _collect_exception_leaves(exc, leaf_ids)
        projected = _project_exception_group(original, leaf_ids)
    if raised:
        if projected is not None:
            raised.append(projected)
        return _new_exception_group("", raised)
    return projected


class _Frame:
    def __init__(
        self,
        vm,
        code,
        globals_,
        locals_=None,
        closure=None,
        function=None,
        args=(),
        kwargs=None,
    ):
        self.vm = vm
        if isinstance(code, CodeRef):
            self.ref = code
            self.code = code.code
            self.path = code.path
        else:
            raise TypeError("VM frames require a custom CodeRef")
        self.globals = globals_
        self.locals = {} if locals_ is None else locals_
        self.stack = []
        self.pc = 0
        self.current_offset = 0
        self.kw_names = None
        self.extended_arg = 0
        self.exc_info = None
        self.yield_from_mode = False
        self.yield_from = None
        self.yield_from_instruction = None
        self.varnames = tuple(self.code.co_varnames)
        self.cellvars = tuple(self.code.co_cellvars)
        self.freevars = tuple(self.code.co_freevars)
        self.names = tuple(self.code.co_names)
        self.consts = tuple(self.code.co_consts)
        self.local_names = self.varnames + self.cellvars + self.freevars
        self.cells = {}
        self.instructions = self.ref.instructions
        self.exception_table = self.ref.exception_table
        if self.ref.pages is not None:
            self.offset_to_pc = LazyOffsetMap(self.ref.pages)
        else:
            self.offset_to_pc = {
                instruction.offset: index
                for index, instruction in enumerate(self.instructions)
            }
            self.offset_to_pc[self.ref.end_offset] = len(self.instructions)

        if function is not None:
            for name in self.varnames:
                self.locals.setdefault(name, _UNINITIALIZED)

        # Cell and free-variable indices in 3.11 address the combined local
        # storage.  Keeping cells by name also works for older code objects.
        for name in self.cellvars:
            self.cells[name] = _Cell()
        if closure:
            for name, cell in zip(self.freevars, closure):
                self.cells[name] = cell
        else:
            for name in self.freevars:
                self.cells[name] = _Cell()

        if function is not None:
            self._bind_arguments(function, tuple(args), kwargs or {})

    @property
    def f_code(self):
        return self.code

    @property
    def f_globals(self):
        return self.globals

    @property
    def f_locals(self):
        return self.locals

    @property
    def f_lineno(self):
        index = min(max(self.pc - 1, 0), max(len(self.instructions) - 1, 0))
        if self.instructions:
            lineno = self.instructions[index].positions.lineno
            if lineno is not None:
                return lineno
        return self.code.co_firstlineno

    def push(self, value):
        self.stack.append(value)

    def pop(self):
        if not self.stack:
            raise RuntimeError("pop from empty VM stack")
        return self.stack.pop()

    def top(self):
        if not self.stack:
            raise RuntimeError("top of empty VM stack")
        return self.stack[-1]

    def cell_name(self, index):
        try:
            return self.local_names[index]
        except IndexError:
            raise IndexError("VM cell index out of range")

    def get_local(self, name):
        if name in self.cells:
            try:
                return _cell_get(self.cells[name])
            except NameError:
                pass
        if name not in self.locals or self.locals[name] is _UNINITIALIZED:
            raise UnboundLocalError(
                "local variable %r referenced before assignment" % name
            )
        return self.locals[name]

    def set_local(self, name, value):
        # A null stack entry is used by LOAD_FAST_AND_CLEAR/STORE_FAST to
        # restore an unbound comprehension variable.  It is not a Python value.
        if value is _NULL:
            # STORE_FAST with the VM's null marker restores an unbound local.
            # Restoring an already-unbound comprehension variable is a no-op,
            # just as it is in CPython's LOAD_FAST_AND_CLEAR/STORE_FAST pair.
            if name in self.cells:
                _cell_set(self.cells[name], _UNINITIALIZED)
            self.locals.pop(name, None)
            return
        self.locals[name] = value
        if name in self.cells:
            _cell_set(self.cells[name], value)

    def local_or_null(self, name):
        """Return a local value, or the VM's null marker when unbound."""
        if name in self.cells:
            try:
                value = _cell_get(self.cells[name])
            except NameError:
                value = _UNINITIALIZED
            if value is not _UNINITIALIZED:
                return value
        value = self.locals.get(name, _UNINITIALIZED)
        return _NULL if value is _UNINITIALIZED else value

    def clear_local(self, name):
        """Implement LOAD_FAST_AND_CLEAR and return the previous value."""
        value = self.local_or_null(name)
        if name in self.cells:
            _cell_set(self.cells[name], _UNINITIALIZED)
        self.locals.pop(name, None)
        if name not in self.varnames and name not in self.cellvars and name not in self.freevars:
            # Class and module locals need not have a predeclared local slot.
            self.locals[name] = _UNINITIALIZED
        return value

    def delete_local(self, name):
        if name in self.cells:
            _cell_set(self.cells[name], _UNINITIALIZED)
        if name in self.locals:
            del self.locals[name]
            return
        raise UnboundLocalError("local variable %r not found" % name)

    def lookup_name(self, name):
        if name in self.locals:
            value = self.locals[name]
            if value is not _UNINITIALIZED:
                return value
            raise UnboundLocalError(
                "local variable %r referenced before assignment" % name
            )
        return self.lookup_global(name)

    def lookup_global(self, name):
        if name in self.globals:
            return self.globals[name]
        try:
            return _c_builtin(name)
        except KeyError:
            pass
        raise NameError("name %r is not defined" % name)

    def store_name(self, name, value):
        self.locals[name] = value
        if name in self.cells:
            _cell_set(self.cells[name], value)

    def delete_name(self, name):
        if name in self.locals:
            del self.locals[name]
            return
        raise NameError("name %r is not defined" % name)

    def jump(self, instruction):
        target = instruction.argval
        if target in self.offset_to_pc:
            self.pc = self.offset_to_pc[target]
            return
        if isinstance(instruction, ISAInstruction):
            raise ValueError("custom ISA jump target is not an instruction boundary")
        # Compatibility fallback for a legacy instruction without a resolved
        # target.  Custom streams always carry explicit target offsets.
        name = _instruction_name(self, instruction)
        if "BACKWARD" in name:
            self.pc -= instruction.arg or 0
        else:
            self.pc += instruction.arg or 0

    def _bind_arguments(self, function, args, kwargs):
        code = self.code
        error_name = getattr(code, "co_qualname", code.co_name)
        argcount = code.co_argcount
        posonly = code.co_posonlyargcount
        names = list(self.varnames[:argcount])
        kwonly_count = code.co_kwonlyargcount
        kwonly_start = argcount
        kwonly_names = list(self.varnames[kwonly_start:kwonly_start + kwonly_count])
        index = kwonly_start + kwonly_count
        vararg_name = None
        kwarg_name = None
        if code.co_flags & 0x04:
            vararg_name = self.varnames[index]
            index += 1
        if code.co_flags & 0x08:
            kwarg_name = self.varnames[index]

        defaults = getattr(function, "_vm_defaults", None) or ()
        kwdefaults = getattr(function, "_vm_kwdefaults", None) or {}
        values = {}
        positional = list(args)
        max_positional = argcount
        if vararg_name is None and len(positional) > max_positional:
            argument_word = "argument" if max_positional == 1 else "arguments"
            given_word = "was" if len(positional) == 1 else "were"
            raise TypeError(
                "%s() takes %d positional %s but %d %s given"
                % (error_name, max_positional, argument_word, len(positional), given_word)
            )
        for name, value in zip(names, positional):
            values[name] = value
        if vararg_name is not None and len(positional) > argcount:
            values[vararg_name] = tuple(positional[argcount:])
        elif vararg_name is not None:
            values[vararg_name] = ()

        remaining = dict(kwargs)
        positional_only_keywords = [name for name in names[:posonly] if name in remaining]
        if positional_only_keywords and kwarg_name is None:
            raise TypeError(
                "%s() got some positional-only arguments passed as keyword arguments: %s"
                % (error_name, ", ".join(repr(name) for name in positional_only_keywords))
            )
        for name in names[posonly:]:
            if name in remaining:
                if name in values:
                    raise TypeError("%s() got multiple values for argument %r" % (error_name, name))
                values[name] = remaining.pop(name)
        for name in kwonly_names:
            if name in remaining:
                values[name] = remaining.pop(name)
        if kwarg_name is not None:
            values[kwarg_name] = remaining
        elif remaining:
            raise TypeError(
                "%s() got an unexpected keyword argument %r"
                % (error_name, next(iter(remaining)))
            )

        # Fill positional defaults from right to left.
        if defaults:
            first_default = argcount - len(defaults)
            for offset, value in enumerate(defaults):
                name = names[first_default + offset]
                if name not in values:
                    values[name] = value
        missing = [name for name in names if name not in values]
        if missing:
            if len(missing) == 1:
                detail = repr(missing[0])
            else:
                detail = ", ".join(repr(name) for name in missing[:-1]) + " and " + repr(missing[-1])
            argument_word = "argument" if len(missing) == 1 else "arguments"
            raise TypeError(
                "%s() missing %d required positional %s: %s"
                % (error_name, len(missing), argument_word, detail)
            )
        missing_kwonly = []
        for name in kwonly_names:
            if name not in values:
                if name in kwdefaults:
                    values[name] = kwdefaults[name]
                else:
                    missing_kwonly.append(name)
        if missing_kwonly:
            if len(missing_kwonly) == 1:
                detail = repr(missing_kwonly[0])
            else:
                detail = ", ".join(repr(name) for name in missing_kwonly[:-1]) + " and " + repr(missing_kwonly[-1])
            argument_word = "argument" if len(missing_kwonly) == 1 else "arguments"
            raise TypeError(
                "%s() missing %d required keyword-only %s: %s"
                % (error_name, len(missing_kwonly), argument_word, detail)
            )
        for name, value in values.items():
            self.set_local(name, value)


class _VMSuper:
    """Provide zero-argument super() using the VM's current frame."""

    def __init__(self, frame):
        self.frame = frame

    def __call__(self, *args):
        if args:
            return builtins.super(*args)
        frame = self.frame
        cell = frame.cells.get("__class__")
        if cell is None or not frame.varnames:
            raise RuntimeError("super(): __class__ cell not found")
        try:
            cls = _cell_get(cell)
            obj = frame.get_local(frame.varnames[0])
        except (NameError, UnboundLocalError):
            raise RuntimeError("super(): __class__ cell not found")
        return builtins.super(cls, obj)


class _BuildClass:
    def __init__(self, vm):
        self.vm = vm

    def __call__(self, function, name, *bases, **kwargs):
        code = getattr(function, "_vm_code", None)
        if code is None:
            return builtins.__build_class__(function, name, *bases, **kwargs)

        class_cell = []

        def exec_body(namespace):
            self.vm.run_class(
                code,
                function._vm_globals,
                namespace,
                getattr(function, "_vm_closure", None),
            )
            # types.new_class does not perform the __build_class__ post-step
            # which initializes __class__ in methods using zero-arg super().
            if "__classcell__" in namespace:
                class_cell.append(namespace.pop("__classcell__"))

        cls = types.new_class(name, bases, kwargs, exec_body)
        if class_cell:
            class_cell[0].cell_contents = cls
        return cls


class _GenericLazy:
    """VM-side evaluator state for a native typing object.

    CPython's compiler intrinsics install evaluators in private C slots.  The
    public constructors do not expose those slots, so the VM keeps the same
    observable lazy behavior here while retaining native typing objects.
    """

    def __init__(self, obj, kind, evaluator=None):
        self.obj = obj
        self.kind = kind
        self.evaluator = evaluator
        self.value = None
        self.evaluated = False
        self.default_evaluator = None
        self.default_value = None
        self.default_evaluated = False


_GENERIC_LAZY = {}


def _generic_value(value):
    """Return the value stored in a cell used by generic-scope bytecode."""
    if isinstance(value, types.CellType):
        return value.cell_contents
    return value


def _generic_values(value):
    value = _generic_value(value)
    if isinstance(value, (tuple, list)):
        return tuple(_generic_value(item) for item in value)
    return value


def _evaluate_generic(value):
    """Evaluate a compiler-generated lazy evaluator, if it is one."""
    value = _generic_value(value)
    if hasattr(value, "_vm_code"):
        return value()
    return value


def _register_generic(obj, kind, evaluator=None):
    # Keep the object alive so its id cannot be reused by an unrelated object.
    _GENERIC_LAZY[id(obj)] = _GenericLazy(obj, kind, evaluator)
    return obj


def _generic_lazy(obj):
    record = _GENERIC_LAZY.get(id(obj))
    if record is not None and record.obj is obj:
        return record
    return None


def _evaluate_generic_record(record):
    if not record.evaluated and record.evaluator is not None:
        record.value = _evaluate_generic(record.evaluator)
        record.evaluated = True
    return record.value


def _evaluate_generic_default(record):
    if not record.default_evaluated and record.default_evaluator is not None:
        record.default_value = _evaluate_generic(record.default_evaluator)
        record.default_evaluated = True
    return record.default_value


def _generic_has_default(record):
    import typing
    # Presence of an evaluator is enough; calling has_default() must not
    # evaluate the default (CPython checks the evaluator pointer directly).
    if record.default_evaluator is not None:
        return True
    return record.default_evaluated and record.default_value is not typing.NoDefault


def _generic_attr(obj, name):
    """Return ``(handled, value)`` for VM-side lazy typing attributes."""
    record = _generic_lazy(obj)
    if record is None:
        return False, None
    # Let the native object raise AttributeError for attributes which its
    # version does not provide (notably evaluate_* before 3.14).
    if name in {
        "__bound__", "__constraints__", "__value__", "__default__",
        "evaluate_bound", "evaluate_constraints", "evaluate_default",
        "evaluate_value", "has_default",
    } and not hasattr(obj, name):
        return False, None
    if name == "__default__" and record.default_evaluator is not None:
        return True, _evaluate_generic_default(record)
    if name == "evaluate_default":
        return True, record.default_evaluator
    if name == "has_default":
        return True, lambda: _generic_has_default(record)
    kind = record.kind
    if kind == "alias":
        if name == "__value__":
            return True, _evaluate_generic_record(record)
        if name == "evaluate_value":
            return True, record.evaluator
        return False, None
    if kind == "bound":
        if name == "__bound__":
            return True, _evaluate_generic_record(record)
        if name == "evaluate_bound":
            return True, record.evaluator
        if name == "__constraints__":
            return True, ()
        if name == "evaluate_constraints":
            return True, None
    elif kind == "constraints":
        if name == "__constraints__":
            return True, _evaluate_generic_record(record)
        if name == "evaluate_constraints":
            return True, record.evaluator
        if name == "__bound__":
            return True, None
        if name == "evaluate_bound":
            return True, None
    elif kind == "plain":
        if name in {"__bound__", "evaluate_bound"}:
            return True, None
        if name == "__constraints__":
            return True, ()
        if name == "evaluate_constraints":
            return True, None
    return False, None


def _make_generic_typevar(name, bound=_UNINITIALIZED, constraints=_UNINITIALIZED):
    import typing
    name = _generic_value(name)
    # Compiler-created type parameters infer variance, unlike the public
    # TypeVar constructor's default.  This also gives the native ``T`` repr.
    obj = typing.TypeVar(name, infer_variance=True)
    if constraints is not _UNINITIALIZED:
        kind = "constraints"
        evaluator = _generic_value(constraints)
    elif bound is not _UNINITIALIZED:
        kind = "bound"
        evaluator = _generic_value(bound)
    else:
        kind = "plain"
        evaluator = None
    return _register_generic(obj, kind, evaluator)


def _make_type_alias(value):
    name, type_params, compute_value = value
    type_params = _generic_values(type_params)
    if type_params is None:
        type_params = ()
    import typing
    # None is only a placeholder.  __value__ is resolved by _generic_attr.
    obj = typing.TypeAliasType(
        _generic_value(name), None, type_params=type_params
    )
    return _register_generic(obj, "alias", _generic_value(compute_value))


def _vm_getattr(obj, name, default=_UNINITIALIZED):
    handled, value = _generic_attr(obj, name)
    if handled:
        return value
    if default is _UNINITIALIZED:
        return getattr(obj, name)
    return getattr(obj, name, default)


def _vm_hasattr(obj, name):
    try:
        _vm_getattr(obj, name)
    except AttributeError:
        return False
    return True


def _annotations_dict(code, annotations):
    if annotations is None:
        return {}
    if isinstance(annotations, dict):
        return annotations
    if not isinstance(annotations, (tuple, list)):
        return {}
    result = {}
    names = list(code.co_varnames[:code.co_argcount + code.co_kwonlyargcount])
    for index in range(0, len(annotations) - 1, 2):
        name = annotations[index]
        if isinstance(name, str):
            result[name] = annotations[index + 1]
    if len(annotations) % 2 and names:
        result["return"] = annotations[-1]
    return result


def _make_function(vm, code, globals_, closure, defaults, kwdefaults, annotations):
    def wrapper(*args, **kwargs):
        return vm.invoke_function(wrapper, args, kwargs)

    wrapper.__name__ = code.co_name
    wrapper.__qualname__ = getattr(code, "co_qualname", code.co_name)
    wrapper.__module__ = globals_.get("__name__")
    wrapper.__defaults__ = defaults
    wrapper.__kwdefaults__ = kwdefaults
    wrapper.__annotations__ = _annotations_dict(code, annotations)
    wrapper._vm = vm
    wrapper._vm_code = code
    wrapper._vm_globals = globals_
    wrapper._vm_closure = closure
    wrapper._vm_defaults = defaults
    wrapper._vm_kwdefaults = kwdefaults
    return wrapper


_BINARY_OPS = {
    "+": operator.add,
    "&": operator.and_,
    "//": operator.floordiv,
    "<<": operator.lshift,
    "@": operator.matmul,
    "*": operator.mul,
    "%": operator.mod,
    "|": operator.or_,
    "**": operator.pow,
    ">>": operator.rshift,
    "-": operator.sub,
    "/": operator.truediv,
    "^": operator.xor,
}
_INPLACE_OPS = {
    "+": operator.iadd,
    "&": operator.iand,
    "//": operator.ifloordiv,
    "<<": operator.ilshift,
    "@": operator.imatmul,
    "*": operator.imul,
    "%": operator.imod,
    "|": operator.ior,
    "**": operator.ipow,
    ">>": operator.irshift,
    "-": operator.isub,
    "/": operator.itruediv,
    "^": operator.ixor,
}
_COMPARE_OPS = {
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
    ">": operator.gt,
    ">=": operator.ge,
    "in": lambda a, b: a in b,
    "not in": lambda a, b: a not in b,
    "is": operator.is_,
    "is not": operator.is_not,
}


class VM:
    def __init__(self, debug=False, isa=None, code_refs=None):
        self.debug = debug
        self.isa = isa
        self.code_refs = {} if code_refs is None else code_refs

    def _frame_for_function(self, function, args=(), kwargs=None):
        return _Frame(
            self,
            function._vm_code,
            function._vm_globals,
            {},
            closure=function._vm_closure,
            function=function,
            args=args,
            kwargs=kwargs,
        )

    def invoke_function(self, function, args=(), kwargs=None):
        flags = function._vm_code.co_flags
        if flags & 0x80:  # CO_COROUTINE
            return _VMCoroutine(self, function, args, kwargs)
        if flags & 0x200:  # CO_ASYNC_GENERATOR
            return _VMAsyncGenerator(self, function, args, kwargs)
        if flags & 0x20:  # CO_GENERATOR
            return _VMGenerator(self, function, args, kwargs)
        frame = self._frame_for_function(function, args, kwargs)
        return self._execute(frame)

    def run(self, code, globals_=None, locals_=None, closure=None):
        if globals_ is None:
            globals_ = {}
        if "__builtins__" not in globals_:
            globals_["__builtins__"] = builtins.__dict__
        if locals_ is None:
            locals_ = globals_
        if not isinstance(code, CodeRef):
            root_ref = self.code_refs.get(())
            if root_ref is not None:
                code = root_ref
            else:
                # LEGACY_RUNTIME_START
                from vm.legacy import prepare
                self.isa, self.code_refs, code = prepare(code)
                # LEGACY_RUNTIME_END
                if not isinstance(code, CodeRef):
                    raise TypeError("a custom CodeRef is required")
        frame = _Frame(self, code, globals_, locals_, closure=closure)
        return self._execute(frame)

    def run_class(self, code, globals_, namespace, closure=None):
        return self.run(code, globals_, namespace, closure=closure)

    def close(self):
        """Wipe decrypted pages and key material for every code object."""
        for ref in self.code_refs.values():
            pages = getattr(ref, "pages", None)
            if pages is not None:
                pages.wipe()
        self.code_refs = {}

    def _execute(self, frame):
        while frame.pc < len(frame.instructions):
            instruction = frame.instructions[frame.pc]
            frame.current_offset = instruction.offset
            frame.pc += 1
            try:
                self._instruction(frame, instruction)
            except _Return as result:
                return result.value
            except _Yield:
                raise
            except _GeneratorCreated:
                raise
            except BaseException as exc:
                if not self._handle_exception(frame, exc, instruction.offset):
                    raise
        return None

    def _throw(self, frame, exc):
        """Inject an exception at a suspended frame's current instruction."""
        if not self._handle_exception(frame, exc, frame.current_offset):
            raise exc
        return self._execute(frame)

    def _handle_exception(self, frame, exc, offset):
        candidates = [
            entry
            for entry in frame.exception_table
            if entry.start <= offset < entry.end
        ]
        if not candidates:
            return False
        entry = max(candidates, key=lambda item: item.start)
        del frame.stack[entry.depth:]
        if entry.lasti:
            frame.push(offset)
        frame.push(exc)
        frame.pc = frame.offset_to_pc[entry.target]
        return True

    def _jump(self, frame, instruction):
        frame.jump(instruction)

    def _invoke_call(self, frame, argc, kwargs=None, kw_names=None):
        """Invoke a callable using either CPython call stack layout.

        Python 3.11 emits ``NULL, callable, args`` while Python 3.13+
        emits ``callable, self_or_null, args``.  The custom ISA retains the
        original instruction stream, so both forms must be accepted.
        """
        needed = argc + 2
        if len(frame.stack) < needed:
            raise RuntimeError("CALL with an invalid stack layout")
        first = frame.stack[-needed]
        second = frame.stack[-needed + 1]
        args = list(frame.stack[-argc:]) if argc else []
        if first is _NULL:
            # Legacy layout: NULL, callable, args.
            function = second
            self_value = _NULL
        else:
            # Current layout: callable, self_or_null, args.
            function = first
            self_value = second
        del frame.stack[-needed:]

        kwargs = {} if kwargs is None else dict(kwargs)
        if kw_names:
            count = len(kw_names)
            if count > len(args):
                raise TypeError("CALL has fewer values than keyword names")
            if count:
                for name, value in zip(kw_names, args[-count:]):
                    if name in kwargs:
                        raise TypeError("multiple values for keyword argument %r" % name)
                    kwargs[name] = value
                args = args[:-count]
        if self_value is not _NULL:
            # A method descriptor can deliberately remain unbound.  Normal
            # attribute loads use a bound method plus NULL instead.
            args.insert(0, self_value)
        if function is builtins.getattr:
            function = _vm_getattr
        elif function is builtins.hasattr:
            function = _vm_hasattr
        if isinstance(function, types.BuiltinFunctionType):
            result = _c_call(function, args, kwargs)
        else:
            result = function(*args, **kwargs)
        frame.push(result)

    def _call(self, frame, instruction):
        argc = instruction.arg or 0
        kw_names = frame.kw_names
        frame.kw_names = None
        self._invoke_call(frame, argc, kw_names=kw_names)

    def _call_kw(self, frame, instruction):
        argc = instruction.arg or 0
        if not frame.stack:
            raise RuntimeError("CALL_KW with an empty stack")
        kw_names = frame.pop()
        if not isinstance(kw_names, tuple) or not all(isinstance(name, str) for name in kw_names):
            raise TypeError("CALL_KW keyword names must be a tuple of strings")
        self._invoke_call(frame, argc, kw_names=kw_names)

    def _call_ex(self, frame, instruction):
        has_kwargs = (
            instruction.operand
            if isinstance(instruction, ISAInstruction)
            else sys.version_info >= (3, 14) or bool(instruction.arg & 1)
        )
        kwargs = frame.pop() if has_kwargs else {}
        if kwargs is _NULL:
            kwargs = {}
        args = frame.pop()
        if len(frame.stack) < 2:
            raise RuntimeError("CALL_FUNCTION_EX with an invalid stack layout")
        if frame.stack[-1] is _NULL:
            # Current layout: callable, NULL, args, kwargs.
            function = frame.stack[-2]
            self_value = _NULL
            del frame.stack[-2:]
        elif frame.stack[-2] is _NULL:
            # Legacy layout: NULL, callable, args, kwargs.
            function = frame.stack[-1]
            self_value = _NULL
            del frame.stack[-2:]
        else:
            # An unbound method descriptor keeps its self slot.
            function = frame.stack[-2]
            self_value = frame.stack[-1]
            del frame.stack[-2:]
            args = (self_value,) + tuple(args)
        if not isinstance(kwargs, dict):
            if not hasattr(kwargs, "keys"):
                raise TypeError(
                    "%s argument after ** must be a mapping, not %s"
                    % (_callable_invocation_name(function), type(kwargs).__name__)
                )
            kwargs = dict(kwargs)
        if not isinstance(args, tuple):
            try:
                iterator = iter(args)
            except TypeError:
                if not hasattr(type(args), "__iter__") and not hasattr(type(args), "__getitem__"):
                    raise TypeError(
                        "%s argument after * must be an iterable, not %s"
                        % (_callable_invocation_name(function), type(args).__name__)
                    ) from None
                raise
            args = tuple(iterator)
        if function is builtins.getattr:
            function = _vm_getattr
        elif function is builtins.hasattr:
            function = _vm_hasattr
        if isinstance(function, types.BuiltinFunctionType):
            result = _c_call(function, args, kwargs)
        else:
            result = function(*args, **kwargs)
        frame.push(result)

    @staticmethod
    def _send_slots(instruction):
        if isinstance(instruction, ISAInstruction) and isinstance(instruction.operand, tuple):
            if instruction.operand and instruction.operand[0] == "send":
                return instruction.operand[1]
        return 3 if sys.version_info >= (3, 15) else 2

    @staticmethod
    def _end_send_slots(instruction):
        if isinstance(instruction, ISAInstruction) and isinstance(instruction.operand, tuple):
            if instruction.operand and instruction.operand[0] == "end_send":
                return instruction.operand[1]
        return 3 if sys.version_info >= (3, 15) else 2

    def _binary_op(self, frame, arg, operand=None):
        right = frame.pop()
        left = frame.pop()
        if operand is None:
            raise ValueError("binary operation requires a semantic operand")
        symbol, inplace = operand
        if symbol == "[]":
            frame.push(left[right])
            return
        operations = _INPLACE_OPS if inplace else _BINARY_OPS
        frame.push(operations[symbol](left, right))

    def _instruction(self, frame, instruction):
        op = _instruction_name(frame, instruction)
        arg = instruction.arg or 0
        custom = isinstance(instruction, ISAInstruction)
        operand = instruction.operand if custom else None
        code = frame.code

        if op in {"CACHE", "NOP", "RESUME", "PRECALL", "COPY_FREE_VARS", "NOT_TAKEN"}:
            return
        if op == "PUSH_NULL":
            frame.push(_NULL)
        elif op == "POP_TOP":
            frame.pop()
        elif op == "LOAD_CONST":
            if custom and operand is not None:
                kind, value = operand
                if kind == "code":
                    value = frame.vm.code_refs[value]
                elif kind == "value":
                    pass
                else:
                    value = frame.consts[value]
            else:
                value = frame.consts[arg]
                if isinstance(value, types.CodeType):
                    path = frame.path + (arg,)
                    value = frame.vm.code_refs.get(path) or CodeRef(value, path=path)
            frame.push(value)
        elif op == "LOAD_SMALL_INT":
            if custom and isinstance(operand, tuple) and operand and operand[0] == "value":
                frame.push(operand[1])
            else:
                frame.push(instruction.argval if instruction.argval is not None else arg)
        elif op == "LOAD_COMMON_CONSTANT":
            if custom and isinstance(operand, tuple) and operand and operand[0] == "value":
                frame.push(operand[1])
            else:
                frame.push(instruction.argval)
        elif op == "RETURN_CONST":
            if custom and isinstance(operand, tuple) and operand:
                if operand[0] == "value":
                    value = operand[1]
                else:
                    value = frame.consts[operand[1]]
                    if isinstance(value, types.CodeType):
                        path = frame.path + (operand[1],)
                        value = frame.vm.code_refs.get(path) or CodeRef(value, path=path)
            else:
                value = instruction.argval
            raise _Return(value)
        elif op == "LOAD_NAME":
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.names[arg]
            )
            value = frame.lookup_name(name)
            frame.push(
                _VMSuper(frame)
                if name == "super" and value is builtins.super
                else value
            )
        elif op == "STORE_NAME":
            frame.store_name(operand if custom else frame.names[arg], frame.pop())
        elif op == "DELETE_NAME":
            frame.delete_name(operand if custom else frame.names[arg])
        elif op == "LOAD_GLOBAL":
            null_first = sys.version_info < (3, 13)
            if custom:
                if len(operand) == 3:
                    name, null, null_first = operand
                else:
                    name, null = operand
            else:
                name = instruction.argval if isinstance(instruction.argval, str) else frame.names[arg >> 1]
                null = bool(arg & 1) if sys.version_info >= (3, 11) else False
            value = frame.lookup_global(name)
            value = (
                _VMSuper(frame)
                if name == "super" and value is builtins.super
                else value
            )
            if null:
                if null_first:
                    frame.push(_NULL)
                    frame.push(value)
                else:
                    frame.push(value)
                    frame.push(_NULL)
            else:
                frame.push(value)
        elif op == "STORE_GLOBAL":
            frame.globals[operand if custom else frame.names[arg]] = frame.pop()
        elif op == "DELETE_GLOBAL":
            name = operand if custom else frame.names[arg]
            if name not in frame.globals:
                raise NameError("name %r is not defined" % name)
            del frame.globals[name]
        elif op in {"LOAD_FAST", "LOAD_FAST_BORROW", "LOAD_FAST_CHECK"}:
            if custom and isinstance(operand, tuple) and len(operand) == 2 and isinstance(operand[1], bool):
                name, is_cell = operand
            else:
                name = operand if custom else (
                    instruction.argval if isinstance(instruction.argval, str) else frame.varnames[arg]
                )
                is_cell = not custom and sys.version_info >= (3, 13) and name in frame.cells
            frame.push(frame.cells[name] if is_cell else frame.get_local(name))
        elif op in {"LOAD_FAST_LOAD_FAST", "LOAD_FAST_BORROW_LOAD_FAST_BORROW"}:
            names = operand if custom else instruction.argval
            if not isinstance(names, (tuple, list)) or len(names) != 2:
                names = (frame.varnames[arg >> 4], frame.varnames[arg & 15])
            for item in names:
                if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bool):
                    name, is_cell = item
                else:
                    name = item
                    is_cell = not custom and sys.version_info >= (3, 13) and name in frame.cells
                frame.push(frame.cells[name] if is_cell else frame.get_local(name))
        elif op == "LOAD_FAST_AND_CLEAR":
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.varnames[arg]
            )
            frame.push(frame.clear_local(name))
        elif op == "STORE_FAST":
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.varnames[arg]
            )
            frame.set_local(name, frame.pop())
        elif op == "STORE_FAST_LOAD_FAST":
            names = operand if custom else instruction.argval
            if not isinstance(names, (tuple, list)) or len(names) != 2:
                names = (frame.varnames[arg >> 4], frame.varnames[arg & 15])
            frame.set_local(names[0], frame.pop())
            frame.push(frame.get_local(names[1]))
        elif op == "STORE_FAST_STORE_FAST":
            names = operand if custom else instruction.argval
            if not isinstance(names, (tuple, list)) or len(names) != 2:
                names = (frame.varnames[arg >> 4], frame.varnames[arg & 15])
            value1 = frame.pop()
            value2 = frame.pop()
            frame.set_local(names[0], value1)
            frame.set_local(names[1], value2)
        elif op == "STORE_FAST_MAYBE_NULL":
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.varnames[arg]
            )
            frame.set_local(name, frame.pop())
        elif op == "DELETE_FAST":
            frame.delete_local(operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.varnames[arg]
            ))
        elif op == "LOAD_ATTR":
            obj = frame.pop()
            if custom:
                name, method = operand if isinstance(operand, tuple) else (operand, False)
            else:
                name = instruction.argval if isinstance(instruction.argval, str) else frame.names[arg]
                method = sys.version_info >= (3, 13) and bool(arg & 1)
            handled, lazy_value = _generic_attr(obj, name)
            value = lazy_value if handled else getattr(obj, name)
            frame.push(value)
            if method:
                frame.push(_NULL)
        elif op in {"LOAD_SUPER_ATTR", "LOAD_SUPER_METHOD", "LOAD_ZERO_SUPER_ATTR", "LOAD_ZERO_SUPER_METHOD"}:
            if custom:
                if isinstance(operand, tuple):
                    name, method, has_class = (list(operand) + [False, False])[:3]
                else:
                    name, method, has_class = operand, False, False
            else:
                name = instruction.argval if isinstance(instruction.argval, str) else frame.names[arg >> 2]
                method = bool(arg & 1)
                has_class = bool(arg & 2)
            self_value = frame.pop()
            class_value = frame.pop()
            super_function = frame.pop()
            if has_class:
                super_object = super_function(class_value, self_value)
            else:
                super_object = super_function()
            value = getattr(super_object, name)
            frame.push(value)
            if method:
                frame.push(_NULL)
        elif op == "LOAD_SPECIAL":
            name = operand if custom else (
                ("__enter__", "__exit__", "__aenter__", "__aexit__")[arg]
            )
            owner = frame.pop()
            # LOAD_SPECIAL starts with [NULL, owner].  Python functions and
            # method descriptors remain unbound and retain owner as the self
            # slot; other descriptors are bound and use NULL instead.
            raw = getattr(type(owner), name)
            if isinstance(raw, (types.FunctionType, types.MethodDescriptorType)):
                frame.push(raw)
                frame.push(owner)
            else:
                frame.push(getattr(owner, name))
                frame.push(_NULL)
        elif op == "LOAD_LOCALS":
            frame.push(frame.locals)
        elif op in {"LOAD_FROM_DICT_OR_DEREF", "LOAD_FROM_DICT_OR_GLOBALS"}:
            name = operand if custom else instruction.argval
            if name in frame.locals:
                frame.push(frame.locals[name])
            elif name in frame.cells:
                frame.push(_cell_get(frame.cells[name]))
            else:
                frame.push(frame.lookup_global(name))
        elif op == "STORE_ATTR":
            obj = frame.pop()
            value = frame.pop()
            setattr(obj, operand if custom else frame.names[arg], value)
        elif op == "DELETE_ATTR":
            obj = frame.pop()
            delattr(obj, operand if custom else frame.names[arg])
        elif op == "LOAD_METHOD":
            obj = frame.pop()
            # A bound method plus NULL has the same call layout as CPython's
            # non-method path and avoids exposing unbound-method internals.
            frame.push(_NULL)
            frame.push(_vm_getattr(obj, operand if custom else frame.names[arg]))
        elif op == "BINARY_SUBSCR":
            key = frame.pop()
            obj = frame.pop()
            frame.push(obj[key])
        elif op == "STORE_SUBSCR":
            key = frame.pop()
            obj = frame.pop()
            value = frame.pop()
            obj[key] = value
        elif op == "DELETE_SUBSCR":
            key = frame.pop()
            obj = frame.pop()
            del obj[key]
        elif op == "BINARY_OP":
            self._binary_op(frame, arg, operand)
        elif op == "UNARY_POSITIVE":
            frame.push(+frame.pop())
        elif op == "UNARY_NEGATIVE":
            frame.push(-frame.pop())
        elif op == "UNARY_NOT":
            frame.push(not frame.pop())
        elif op == "UNARY_INVERT":
            frame.push(~frame.pop())
        elif op == "TO_BOOL":
            frame.stack[-1] = bool(frame.top())
        elif op == "BINARY_SLICE":
            stop = frame.pop()
            start = frame.pop()
            container = frame.pop()
            frame.push(container[start:stop])
        elif op == "STORE_SLICE":
            stop = frame.pop()
            start = frame.pop()
            container = frame.pop()
            value = frame.pop()
            container[start:stop] = value
        elif op == "GET_ITER":
            iterator = iter(frame.pop())
            frame.push(iterator)
            slots = 1
            yield_from = False
            if custom and isinstance(operand, tuple):
                slots, yield_from = operand
            elif sys.version_info >= (3, 15):
                slots = 2
                yield_from = arg == 3
            if slots == 2:
                frame.push(_NULL)
            if yield_from:
                frame.yield_from_mode = True
                frame.yield_from = None
                frame.yield_from_instruction = None
        elif op == "GET_YIELD_FROM_ITER":
            frame.stack[-1] = iter(frame.top())
            frame.yield_from_mode = True
            frame.yield_from = None
            frame.yield_from_instruction = None
        elif op == "FOR_ITER":
            slots = 2 if sys.version_info >= (3, 15) else 1
            if custom and isinstance(operand, tuple) and len(operand) == 3 and operand[0] == "for_iter":
                slots = operand[2]
            elif custom and isinstance(operand, tuple) and len(operand) == 2 and isinstance(operand[1], int):
                slots = operand[1]
            iterator = frame.stack[-slots]
            try:
                value = next(iterator)
            except StopIteration:
                target_pc = frame.offset_to_pc.get(instruction.argval)
                target_name = None
                following_name = None
                if target_pc is not None and target_pc < len(frame.instructions):
                    target_name = _instruction_name(frame, frame.instructions[target_pc])
                    if target_pc + 1 < len(frame.instructions):
                        following_name = _instruction_name(frame, frame.instructions[target_pc + 1])
                if target_name == "END_FOR" and following_name == "POP_TOP":
                    # Python 3.13 pops the iterator and skips END_FOR/POP_TOP.
                    frame.pop()
                    frame.pc = target_pc + 2
                elif target_name == "END_FOR" and following_name == "POP_ITER":
                    # Python 3.14/3.15 leave cleanup to POP_ITER.
                    frame.pc = target_pc + 1
                else:
                    # Python 3.11 and already-normalized streams jump directly
                    # to the first instruction after the loop.
                    frame.pop()
                    self._jump(frame, instruction)
            else:
                frame.push(value)
        elif op == "END_FOR":
            frame.pop()
        elif op == "POP_ITER":
            slots = 2 if sys.version_info >= (3, 15) else 1
            if custom and isinstance(operand, tuple) and operand:
                slots = operand[0]
            for _ in range(slots):
                frame.pop()
        elif op in {
            "JUMP_FORWARD", "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT",
            "POP_JUMP_FORWARD_IF_FALSE", "POP_JUMP_FORWARD_IF_TRUE",
            "POP_JUMP_FORWARD_IF_NONE", "POP_JUMP_FORWARD_IF_NOT_NONE",
            "POP_JUMP_BACKWARD_IF_FALSE", "POP_JUMP_BACKWARD_IF_TRUE",
            "POP_JUMP_BACKWARD_IF_NONE", "POP_JUMP_BACKWARD_IF_NOT_NONE",
            "JUMP_IF_FALSE_OR_POP", "JUMP_IF_TRUE_OR_POP",
            "JUMP", "JUMP_IF_FALSE", "JUMP_IF_TRUE",
            "POP_JUMP_IF_FALSE", "POP_JUMP_IF_TRUE",
            "POP_JUMP_IF_NONE", "POP_JUMP_IF_NOT_NONE",
        }:
            if custom and operand is not None:
                kind = operand[0]
                if kind == "jump":
                    self._jump(frame, instruction)
                elif kind == "keep":
                    value = frame.top()
                    if _condition_matches(operand[1], value):
                        self._jump(frame, instruction)
                    else:
                        frame.pop()
                else:
                    value = frame.pop()
                    if _condition_matches(operand[1], value):
                        self._jump(frame, instruction)
            elif op in {"JUMP_IF_FALSE_OR_POP", "JUMP_IF_FALSE"}:
                if not frame.top():
                    self._jump(frame, instruction)
                else:
                    frame.pop()
            elif op in {"JUMP_IF_TRUE_OR_POP", "JUMP_IF_TRUE"}:
                if frame.top():
                    self._jump(frame, instruction)
                else:
                    frame.pop()
            elif op.startswith("POP_JUMP"):
                value = frame.pop()
                take = (
                    (op.endswith("IF_FALSE") and not value)
                    or (op.endswith("IF_TRUE") and bool(value))
                    or (op.endswith("IF_NONE") and value is None)
                    or (op.endswith("IF_NOT_NONE") and value is not None)
                )
                if take:
                    self._jump(frame, instruction)
            else:
                self._jump(frame, instruction)
        elif op == "COMPARE_OP":
            right = frame.pop()
            left = frame.pop()
            if custom and isinstance(operand, tuple):
                comparison, convert_bool = operand
            else:
                comparison = operand if custom else instruction.argval
                convert_bool = not custom and sys.version_info >= (3, 13) and bool(arg & 16)
            result = _COMPARE_OPS[comparison](left, right)
            frame.push(bool(result) if convert_bool else result)
        elif op == "IS_OP":
            right = frame.pop()
            left = frame.pop()
            negate = operand if custom else bool(arg)
            frame.push((left is not right) if negate else (left is right))
        elif op == "CONTAINS_OP":
            container = frame.pop()
            value = frame.pop()
            result = value in container
            negate = operand if custom else bool(arg)
            frame.push(not result if negate else result)
        elif op in {"BUILD_TUPLE", "BUILD_LIST", "BUILD_SET"}:
            values = [frame.pop() for _ in range(arg)][::-1]
            frame.push(tuple(values) if op == "BUILD_TUPLE" else list(values) if op == "BUILD_LIST" else set(values))
        elif op == "BUILD_MAP":
            values = [frame.pop() for _ in range(arg * 2)][::-1]
            frame.push(dict(zip(values[::2], values[1::2])))
        elif op == "BUILD_CONST_KEY_MAP":
            keys = frame.pop()
            values = [frame.pop() for _ in range(arg)][::-1]
            frame.push(dict(zip(keys, values)))
        elif op == "BUILD_STRING":
            values = [frame.pop() for _ in range(arg)][::-1]
            frame.push("".join(values))
        elif op == "BUILD_INTERPOLATION":
            # t-strings use the same conversion numbering as FORMAT_VALUE.
            # The optional format-spec slot is present only when bit 0 is set.
            format_spec = frame.pop() if arg & 1 else ""
            expression = frame.pop()
            value = frame.pop()
            conversion = (None, "s", "r", "a")[arg >> 2]
            from string.templatelib import Interpolation
            frame.push(Interpolation(value, expression, conversion, format_spec))
        elif op == "BUILD_TEMPLATE":
            interpolations = frame.pop()
            strings = frame.pop()
            from string.templatelib import Template
            parts = []
            for index in range(max(len(strings), len(interpolations))):
                if index < len(strings):
                    parts.append(strings[index])
                if index < len(interpolations):
                    parts.append(interpolations[index])
            frame.push(Template(*parts))
        elif op == "BUILD_SLICE":
            if arg == 2:
                stop = frame.pop()
                start = frame.pop()
                frame.push(slice(start, stop))
            elif arg == 3:
                step = frame.pop()
                stop = frame.pop()
                start = frame.pop()
                frame.push(slice(start, stop, step))
            else:
                raise ValueError("BUILD_SLICE expects 2 or 3 arguments")
        elif op == "LIST_TO_TUPLE":
            frame.push(tuple(frame.pop()))
        elif op == "LIST_APPEND":
            value = frame.pop()
            frame.stack[-arg].append(value)
        elif op == "LIST_EXTEND":
            values = frame.pop()
            frame.stack[-arg].extend(values)
        elif op == "SET_ADD":
            value = frame.pop()
            frame.stack[-arg].add(value)
        elif op == "SET_UPDATE":
            values = frame.pop()
            frame.stack[-arg].update(values)
        elif op == "MAP_ADD":
            value = frame.pop()
            key = frame.pop()
            frame.stack[-arg][key] = value
        elif op in {"DICT_UPDATE", "DICT_MERGE"}:
            other = frame.pop()
            target = frame.stack[-arg]
            if op == "DICT_MERGE":
                callable_depth = arg + (3 if sys.version_info >= (3, 13) else 2)
                function = (
                    frame.stack[-callable_depth]
                    if len(frame.stack) >= callable_depth
                    else None
                )
                if not hasattr(other, "keys"):
                    raise TypeError(
                        "%s argument after ** must be a mapping, not %s"
                        % (_callable_invocation_name(function), type(other).__name__)
                    )
                for key in other:
                    if key in target:
                        name = _callable_error_name(function)
                        raise TypeError(
                            "%s() got multiple values for keyword argument %r"
                            % (name, key)
                        )
            target.update(other)
        elif op == "UNPACK_SEQUENCE":
            values = list(frame.pop())
            if len(values) != arg:
                raise ValueError("too many or too few values to unpack")
            for value in reversed(values):
                frame.push(value)
        elif op == "UNPACK_EX":
            values = list(frame.pop())
            before, after = operand if custom else (arg & 0xFF, arg >> 8)
            if len(values) < before + after:
                raise ValueError("not enough values to unpack")
            middle = values[before:len(values) - after if after else len(values)]
            result = values[:before] + [middle] + (values[len(values) - after:] if after else [])
            for value in reversed(result):
                frame.push(value)
        elif op == "COPY":
            frame.push(frame.stack[-arg])
        elif op == "SWAP":
            if arg > 1:
                frame.stack[-arg], frame.stack[-1] = frame.stack[-1], frame.stack[-arg]
        elif op == "CALL":
            self._call(frame, instruction)
        elif op == "CALL_KW":
            self._call_kw(frame, instruction)
        elif op == "CALL_FUNCTION_EX":
            self._call_ex(frame, instruction)
        elif op == "KW_NAMES":
            frame.kw_names = operand if custom else frame.consts[arg]
        elif op == "MAKE_FUNCTION":
            function_code = frame.pop()
            new_style = bool(
                custom and isinstance(operand, tuple) and operand and operand[0] == "new"
            ) or (not custom and sys.version_info >= (3, 13))
            if new_style:
                # Attributes are emitted by SET_FUNCTION_ATTRIBUTE after the
                # code object has been wrapped.  Their values remain below the
                # function on the stack until that instruction consumes them.
                closure = defaults = kwdefaults = annotations = None
            else:
                if custom:
                    has_defaults, has_kwdefaults, has_annotations, has_closure = operand
                else:
                    has_defaults = bool(arg & 0x01)
                    has_kwdefaults = bool(arg & 0x02)
                    has_annotations = bool(arg & 0x04)
                    has_closure = bool(arg & 0x08)
                closure = frame.pop() if has_closure else None
                annotations = frame.pop() if has_annotations else None
                kwdefaults = frame.pop() if has_kwdefaults else None
                defaults = frame.pop() if has_defaults else None
            frame.push(_make_function(
                self, function_code, frame.globals, closure, defaults,
                kwdefaults, annotations,
            ))
        elif op == "SET_FUNCTION_ATTRIBUTE":
            function = frame.pop()
            attribute = frame.pop()
            if arg & 0x10:
                # 3.14+ uses lazy annotations through an __annotate__ callable.
                function.__annotate__ = attribute
                function._vm_annotate = attribute
            elif arg & 0x08:
                function._vm_closure = attribute
            elif arg & 0x04:
                function.__annotations__ = (
                    attribute if isinstance(attribute, dict) else _annotations_dict(frame.code, attribute)
                )
            elif arg & 0x02:
                function._vm_kwdefaults = attribute
                function.__kwdefaults__ = attribute
            elif arg & 0x01:
                function._vm_defaults = attribute
                function.__defaults__ = attribute
            else:
                raise ValueError("unknown function attribute %r" % arg)
            frame.push(function)
        elif op == "LOAD_BUILD_CLASS":
            frame.push(_BuildClass(self))
        elif op == "LOAD_CLOSURE":
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.cell_name(arg)
            )
            frame.push(frame.cells[name])
        elif op == "LOAD_DEREF":
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.cell_name(arg)
            )
            frame.push(_cell_get(frame.cells[name]))
        elif op == "STORE_DEREF":
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.cell_name(arg)
            )
            value = frame.pop()
            _cell_set(frame.cells[name], value)
        elif op == "DELETE_DEREF":
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.cell_name(arg)
            )
            _cell_set(frame.cells[name], _UNINITIALIZED)
            frame.locals.pop(name, None)
        elif op == "LOAD_CLASSDEREF":
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.cell_name(arg)
            )
            if name in frame.locals:
                frame.push(frame.locals[name])
            elif name in frame.cells:
                frame.push(_cell_get(frame.cells[name]))
            else:
                frame.push(frame.lookup_global(name))
        elif op == "MAKE_CELL":
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.cell_name(arg)
            )
            if name not in frame.cells:
                value = frame.locals.get(name, _UNINITIALIZED)
                frame.cells[name] = _Cell(value)
        elif op == "RETURN_VALUE":
            raise _Return(frame.pop())
        elif op == "RETURN_GENERATOR":
            # The creation frame is copied at the instruction following this
            # one (normally POP_TOP).  Run the prologue before the first send;
            # that POP_TOP then consumes the sent value on generator resume.
            raise _GeneratorCreated()
        elif op == "YIELD_VALUE":
            if frame.yield_from_mode and (
                frame.pc < 2
                or _instruction_name(
                    frame, frame.instructions[frame.pc - 2]
                ) != "SEND"
            ):
                frame.yield_from_mode = False
                frame.yield_from = None
                frame.yield_from_instruction = None
            raise _Yield(frame.pop())
        elif op == "SEND":
            slots = self._send_slots(instruction)
            value = frame.pop()
            receiver = frame.stack[-slots + 1] if slots == 3 else frame.top()
            is_yield_from = frame.yield_from_mode
            try:
                if hasattr(receiver, "send"):
                    result = receiver.send(value)
                elif value is None:
                    result = next(receiver)
                else:
                    raise TypeError("iterator does not support send()")
            except StopIteration as stopped:
                # Newer SEND instructions jump to END_SEND with the receiver
                # and return value still on the stack.  The 3.11 exit target
                # is already past the loop and needs the receiver replaced.
                target_pc = frame.offset_to_pc.get(instruction.argval)
                target_name = None
                if target_pc is not None and target_pc < len(frame.instructions):
                    target_name = _instruction_name(frame, frame.instructions[target_pc])
                if target_name == "END_SEND":
                    frame.push(stopped.value)
                else:
                    # Keep the receiver/index slots intact only when an
                    # END_SEND will consume them; otherwise replace receiver.
                    if slots == 3:
                        frame.stack[-2] = stopped.value
                        del frame.stack[-1]
                    else:
                        frame.stack[-1] = stopped.value
                frame.yield_from_mode = False
                frame.yield_from = None
                frame.yield_from_instruction = None
                self._jump(frame, instruction)
            except BaseException:
                if is_yield_from:
                    frame.yield_from_mode = False
                    frame.yield_from = None
                    frame.yield_from_instruction = None
                raise
            else:
                if is_yield_from:
                    frame.yield_from = receiver
                    frame.yield_from_instruction = instruction
                frame.push(result)
        elif op == "END_SEND":
            slots = self._end_send_slots(instruction)
            value = frame.pop()
            for _ in range(slots - 1):
                frame.pop()
            frame.push(value)
        elif op == "CLEANUP_THROW":
            exc = frame.pop()
            if not isinstance(exc, StopIteration):
                raise exc
            value = exc.value
            slots = 3 if sys.version_info >= (3, 15) else 2
            if isinstance(instruction, ISAInstruction) and isinstance(instruction.operand, tuple):
                if instruction.operand and instruction.operand[0] == "cleanup_throw":
                    slots = instruction.operand[1]
            # Discard the suspended receiver and sent value, retaining the
            # null/index slot required by the following END_SEND on 3.15+.
            if slots == 3:
                null_value = frame.stack[-2] if len(frame.stack) >= 2 else _NULL
                if len(frame.stack) >= 3:
                    del frame.stack[-3:]
                frame.push(None)
                frame.push(null_value)
            else:
                if len(frame.stack) >= 2:
                    del frame.stack[-2:]
                frame.push(None)
            frame.push(value)
        elif op == "PRINT_EXPR":
            value = frame.pop()
            if value is not None:
                print(repr(value))
        elif op == "LOAD_ASSERTION_ERROR":
            frame.push(AssertionError)
        elif op == "RAISE_VARARGS":
            if arg == 0:
                exc = frame.exc_info
                if exc is None:
                    exc = sys.exc_info()[1]
                if exc is None:
                    raise RuntimeError("No active exception to reraise")
                raise exc
            if arg == 1:
                raise frame.pop()
            if arg == 2:
                cause = frame.pop()
                exc = frame.pop()
                raise exc from cause
            raise ValueError("invalid RAISE_VARARGS argument")
        elif op == "RERAISE":
            raise frame.pop()
        elif op == "PUSH_EXC_INFO":
            value = frame.top()
            frame.stack[-1] = frame.exc_info if frame.exc_info is not None else None
            frame.push(value)
            frame.exc_info = value
        elif op == "CHECK_EXC_MATCH":
            expected = frame.pop()
            value = frame.top()
            frame.push(isinstance(value, expected))
        elif op == "POP_EXCEPT":
            frame.exc_info = frame.pop()
        elif op == "BEFORE_WITH":
            manager = frame.top()
            enter = manager.__enter__
            exit_func = manager.__exit__
            frame.stack[-1] = exit_func
            frame.push(enter())
        elif op == "WITH_EXCEPT_START":
            exc = frame.top()
            if custom and sys.version_info >= (3, 14):
                # exit_func, exit_self, lasti, previous_exc, exc_info
                exit_func = frame.stack[-5]
                exit_self = frame.stack[-4]
                args = (type(exc), exc, exc.__traceback__)
                if exit_self is not _NULL:
                    args = (exit_self,) + args
                frame.push(exit_func(*args))
            else:
                exit_func = frame.stack[-4]
                frame.push(exit_func(type(exc), exc, exc.__traceback__))
        elif op == "FORMAT_VALUE":
            if custom:
                conversion, has_format_spec = operand
            else:
                conversion, has_format_spec = arg & 0x03, bool(arg & 0x04)
            fmt_spec = frame.pop() if has_format_spec else ""
            value = frame.pop()
            if conversion == 1:
                value = str(value)
            elif conversion == 2:
                value = repr(value)
            elif conversion == 3:
                value = ascii(value)
            frame.push(format(value, fmt_spec))
        elif op == "CONVERT_VALUE":
            value = frame.pop()
            if arg == 1:
                value = str(value)
            elif arg == 2:
                value = repr(value)
            elif arg == 3:
                value = ascii(value)
            else:
                raise ValueError("unknown conversion %r" % arg)
            frame.push(value)
        elif op == "FORMAT_SIMPLE":
            frame.push(format(frame.pop()))
        elif op == "FORMAT_WITH_SPEC":
            fmt_spec = frame.pop()
            value = frame.pop()
            frame.push(format(value, fmt_spec))
        elif op == "CALL_INTRINSIC_1":
            value = frame.pop()
            if arg == 1:  # INTRINSIC_PRINT
                if value is not None:
                    print(repr(value))
                frame.push(None)
            elif arg == 2:  # INTRINSIC_IMPORT_STAR
                names = getattr(value, "__all__", None)
                if names is None:
                    names = [name for name in value.__dict__ if not name.startswith("_")]
                for name in names:
                    frame.locals[name] = getattr(value, name)
                frame.push(None)
            elif arg == 3:  # INTRINSIC_STOPITERATION_ERROR
                message = None
                if isinstance(value, StopIteration):
                    flags = frame.code.co_flags
                    if flags & 0x200:
                        message = "async generator raised StopIteration"
                    elif flags & 0x80:
                        message = "coroutine raised StopIteration"
                    else:
                        message = "generator raised StopIteration"
                elif isinstance(value, StopAsyncIteration) and frame.code.co_flags & 0x200:
                    message = "async generator raised StopAsyncIteration"
                if message is not None:
                    error = RuntimeError(message)
                    error.__cause__ = value
                    error.__context__ = value
                    frame.push(error)
                else:
                    frame.push(value)
            elif arg == 4:  # INTRINSIC_ASYNC_GEN_WRAP
                frame.push(_AsyncGenValue(value))
            elif arg == 5:  # INTRINSIC_UNARY_POSITIVE
                frame.push(+value)
            elif arg == 6:  # INTRINSIC_LIST_TO_TUPLE
                frame.push(tuple(value))
            elif arg == 7:  # INTRINSIC_TYPEVAR
                frame.push(_make_generic_typevar(value))
            elif arg == 8:  # INTRINSIC_PARAMSPEC
                import typing
                obj = typing.ParamSpec(
                    _generic_value(value), infer_variance=True
                )
                frame.push(_register_generic(obj, "plain"))
            elif arg == 9:  # INTRINSIC_TYPEVARTUPLE
                import typing
                name = _generic_value(value)
                if sys.version_info >= (3, 15):
                    obj = typing.TypeVarTuple(name, infer_variance=True)
                else:
                    obj = typing.TypeVarTuple(name)
                frame.push(_register_generic(obj, "plain"))
            elif arg == 10:  # INTRINSIC_SUBSCRIPT_GENERIC
                import typing
                params = _generic_values(value)
                try:
                    frame.push(typing._GenericAlias(typing.Generic, params))
                except AttributeError:
                    frame.push(typing.Generic[params])
            elif arg == 11:  # INTRINSIC_TYPEALIAS
                frame.push(_make_type_alias(value))
            else:
                raise NotImplementedError("VM intrinsic 1 opcode %r is not implemented" % arg)
        elif op == "CALL_INTRINSIC_2":
            value1 = frame.pop()
            value2 = frame.pop()
            if arg == 1:  # INTRINSIC_PREP_RERAISE_STAR
                frame.push(_prepare_reraise_star(value2, value1))
            elif arg == 2:  # INTRINSIC_TYPEVAR_WITH_BOUND
                frame.push(_make_generic_typevar(value2, bound=value1))
            elif arg == 3:  # INTRINSIC_TYPEVAR_WITH_CONSTRAINTS
                frame.push(_make_generic_typevar(value2, constraints=value1))
            elif arg == 4:  # INTRINSIC_SET_FUNCTION_TYPE_PARAMS
                function = value2
                function.__type_params__ = _generic_values(value1)
                frame.push(function)
            elif arg == 5:  # INTRINSIC_SET_TYPEPARAM_DEFAULT
                record = _generic_lazy(value2)
                if record is None:
                    raise NotImplementedError(
                        "VM cannot attach a default to a non-VM type parameter"
                    )
                record.default_evaluator = _generic_value(value1)
                record.default_evaluated = False
                frame.push(value2)
            else:
                raise NotImplementedError("VM intrinsic 2 opcode %r is not implemented" % arg)
        elif op == "IMPORT_NAME":
            fromlist = frame.pop()
            level = frame.pop()
            if custom:
                name = operand
            elif isinstance(instruction.argval, str):
                name = instruction.argval
            else:
                # 3.15 packs lazy/eager flags into the low two bits.
                name = frame.names[arg >> 2 if sys.version_info >= (3, 15) else arg]
            frame.push(__import__(name, frame.globals, frame.locals, fromlist, level))
        elif op == "IMPORT_FROM":
            module = frame.top()
            name = operand if custom else (
                instruction.argval if isinstance(instruction.argval, str) else frame.names[arg]
            )
            try:
                frame.push(getattr(module, name))
            except AttributeError:
                frame.push(__import__(module.__name__ + "." + name, frame.globals, frame.locals, (name,), 0))
        elif op == "IMPORT_STAR":
            module = frame.pop()
            names = getattr(module, "__all__", None)
            if names is None:
                names = [name for name in module.__dict__ if not name.startswith("_")]
            for name in names:
                frame.locals[name] = getattr(module, name)
        elif op == "SETUP_ANNOTATIONS":
            if "__annotations__" not in frame.locals:
                frame.locals["__annotations__"] = {}
        elif op == "GET_LEN":
            frame.push(len(frame.top()))
        elif op == "MATCH_MAPPING":
            frame.push(isinstance(frame.top(), collections.abc.Mapping))
        elif op == "MATCH_SEQUENCE":
            value = frame.top()
            frame.push(
                isinstance(value, collections.abc.Sequence)
                and not isinstance(value, (str, bytes, bytearray))
            )
        elif op == "MATCH_KEYS":
            keys = frame.top()
            subject = frame.stack[-2]
            try:
                values = tuple(subject[key] for key in keys)
            except (KeyError, TypeError, AttributeError):
                values = None
            frame.push(values)
        elif op == "MATCH_CLASS":
            names = frame.pop()
            cls = frame.pop()
            subject = frame.top()
            attrs = None
            if isinstance(subject, cls):
                try:
                    positional_names = getattr(cls, "__match_args__", ())
                    values = [
                        getattr(subject, positional_names[index])
                        for index in range(arg)
                    ]
                    values.extend(getattr(subject, name) for name in names)
                    attrs = tuple(values)
                except (AttributeError, IndexError, TypeError):
                    attrs = None
            frame.stack[-1] = attrs
        elif op == "GET_AITER":
            frame.stack[-1] = frame.top().__aiter__()
        elif op == "GET_ANEXT":
            awaitable = frame.top().__anext__()
            if hasattr(awaitable, "__await__"):
                awaitable = awaitable.__await__()
            frame.push(awaitable)
        elif op == "GET_AWAITABLE":
            value = frame.pop()
            if not hasattr(value, "__await__"):
                raise TypeError("object %r can't be used in 'await' expression" % value)
            frame.push(value.__await__())
        elif op == "BEFORE_ASYNC_WITH":
            manager = frame.top()
            enter = manager.__aenter__
            exit_func = manager.__aexit__
            frame.stack[-1] = exit_func
            frame.push(enter())
        elif op == "END_ASYNC_FOR":
            exc = frame.pop()
            if isinstance(exc, StopAsyncIteration):
                frame.pop()
            else:
                raise exc
        elif op == "ASYNC_GEN_WRAP":
            frame.stack[-1] = _AsyncGenValue(frame.top())
        elif op == "CHECK_EG_MATCH":
            match_type = frame.pop()
            exc_value = frame.top()
            if exc_value is None:
                match = rest = None
            elif isinstance(exc_value, match_type):
                rest = None
                match = (
                    exc_value
                    if _is_exception_group(exc_value)
                    else _new_exception_group("", (exc_value,))
                )
            elif _is_exception_group(exc_value):
                match, rest = exc_value.split(match_type)
            else:
                match = rest = None
            if match is None:
                frame.push(None)
            else:
                frame.stack[-1] = rest
                frame.push(match)
                frame.exc_info = match
        elif op == "PREP_RERAISE_STAR":
            exceptions = frame.pop()
            original = frame.pop()
            frame.push(_prepare_reraise_star(original, exceptions))
        elif op == "EXTENDED_ARG":
            frame.extended_arg = (frame.extended_arg << 8) | arg
        else:
            raise NotImplementedError("VM opcode %s is not implemented" % op)


class _VMGenerator:
    def __init__(self, vm, function, args=(), kwargs=None):
        self._vm = vm
        self._function = function
        self.__name__ = function.__name__
        self.__qualname__ = function.__qualname__
        self._frame = vm._frame_for_function(function, args, kwargs)
        self._started = False
        self._finished = False
        self._running = False
        self._awaitable = None

    @property
    def gi_code(self):
        return self._frame.code

    @property
    def gi_frame(self):
        return None if self._finished else self._frame

    @property
    def gi_running(self):
        return self._running

    def _stop_iteration_message(self):
        flags = self._function._vm_code.co_flags
        if flags & 0x200:
            return "async generator raised StopIteration"
        if flags & 0x80:
            return "coroutine raised StopIteration"
        return "generator raised StopIteration"

    def _raise_stop_iteration(self, result):
        if result is None:
            raise StopIteration()
        raise StopIteration(result)

    def _remember_awaitable(self):
        """Remember the iterator suspended by a coroutine's SEND/YIELD pair."""
        self._awaitable = None
        if self._frame.pc < 2 or not self._frame.stack:
            return
        previous = self._frame.instructions[self._frame.pc - 2]
        if _instruction_name(self._frame, previous) == "SEND":
            slots = self._vm._send_slots(previous)
            if slots == 3 and len(self._frame.stack) >= 2:
                self._awaitable = self._frame.stack[-2]
            elif self._frame.stack:
                self._awaitable = self._frame.stack[-1]

    def __iter__(self):
        return self

    def __next__(self):
        return self.send(None)

    def send(self, value):
        if self._finished:
            raise StopIteration
        if not self._started and value is not None:
            raise TypeError("can't send non-None value to a just-started generator")
        if not self._started:
            # RETURN_GENERATOR creates the suspended frame in CPython.  Execute
            # any version-specific prologue first, but do not push the send
            # value until that prologue has finished.
            try:
                self._vm._execute(self._frame)
            except _GeneratorCreated:
                pass
        self._started = True
        self._awaitable = None
        self._frame.push(value)
        self._running = True
        try:
            try:
                result = self._vm._execute(self._frame)
            except _Yield as yielded:
                self._remember_awaitable()
                return yielded.value
        except StopIteration as stopped:
            self._finished = True
            self._awaitable = None
            raise RuntimeError(self._stop_iteration_message()) from stopped
        except BaseException:
            self._finished = True
            self._awaitable = None
            raise
        finally:
            self._running = False
        self._finished = True
        self._awaitable = None
        self._raise_stop_iteration(result)

    @staticmethod
    def _throw_exception(exc, value, traceback):
        if isinstance(exc, type):
            if not issubclass(exc, BaseException):
                raise TypeError("exceptions must derive from BaseException")
            exception = exc(value) if value is not None else exc()
        elif isinstance(exc, BaseException):
            if value is not None:
                raise TypeError("instance exception may not have a separate value")
            exception = exc
        else:
            raise TypeError("exceptions must derive from BaseException")
        if traceback is not None:
            exception = exception.with_traceback(traceback)
        return exception

    def _delegated_outcome(self, action):
        try:
            return True, action()
        except _Yield as yielded:
            return False, yielded.value

    def _throw_delegated(self, exception):
        """Throw into the active yield-from receiver and resume its owner."""
        frame = self._frame
        receiver = frame.yield_from
        send_instruction = frame.yield_from_instruction
        self._awaitable = None
        self._running = True
        returned = False
        result = None
        try:
            try:
                result = receiver.throw(exception)
            except StopIteration as stopped:
                # The receiver returned.  Continue at SEND's exit target with
                # the same receiver/index layout as the normal SEND path.
                target_pc = frame.offset_to_pc[send_instruction.argval]
                target_name = None
                if target_pc < len(frame.instructions):
                    target_name = _instruction_name(frame, frame.instructions[target_pc])
                if target_name == "END_SEND":
                    frame.push(stopped.value)
                elif self._vm._send_slots(send_instruction) == 3:
                    frame.stack[-2] = stopped.value
                    del frame.stack[-1]
                else:
                    frame.stack[-1] = stopped.value
                frame.pc = target_pc
                frame.yield_from_mode = False
                frame.yield_from = None
                frame.yield_from_instruction = None
                returned, result = self._delegated_outcome(
                    lambda: self._vm._execute(frame)
                )
            except BaseException as exc:
                # An exception escaping the receiver belongs at the outer
                # yield-from expression, where the outer handlers can catch it.
                frame.yield_from_mode = False
                frame.yield_from = None
                frame.yield_from_instruction = None
                returned, result = self._delegated_outcome(
                    lambda: self._vm._throw(frame, exc)
                )
            else:
                # The receiver yielded; the outer frame remains suspended at
                # the same yield-from point for a later send/throw/close.
                returned = False
        except StopIteration as stopped:
            self._finished = True
            self._awaitable = None
            self._running = False
            raise RuntimeError(self._stop_iteration_message()) from stopped
        except BaseException:
            self._finished = True
            self._awaitable = None
            self._running = False
            raise
        self._running = False
        if not returned:
            return result
        self._finished = True
        self._awaitable = None
        self._raise_stop_iteration(result)

    def throw(self, exc, value=None, traceback=None):
        exception = self._throw_exception(exc, value, traceback)
        if self._finished or not self._started:
            self._finished = True
            self._awaitable = None
            raise exception
        if (
            self._frame.yield_from_mode
            and self._frame.yield_from is not None
            and hasattr(self._frame.yield_from, "throw")
        ):
            return self._throw_delegated(exception)
        self._awaitable = None
        self._running = True
        try:
            try:
                result = self._vm._throw(self._frame, exception)
            except _Yield as yielded:
                self._remember_awaitable()
                return yielded.value
        except StopIteration as stopped:
            self._finished = True
            self._awaitable = None
            raise RuntimeError(self._stop_iteration_message()) from stopped
        except BaseException:
            self._finished = True
            self._awaitable = None
            raise
        finally:
            self._running = False
        self._finished = True
        self._awaitable = None
        self._raise_stop_iteration(result)

    def close(self):
        if self._finished:
            return None
        if not self._started:
            self._finished = True
            self._awaitable = None
            return None
        try:
            self.throw(GeneratorExit())
        except (GeneratorExit, StopIteration):
            self._finished = True
            self._awaitable = None
            return None
        except BaseException:
            self._finished = True
            self._awaitable = None
            raise
        # The generator is still suspended at the yield which ignored
        # GeneratorExit; native generators remain usable after this error.
        raise RuntimeError("generator ignored GeneratorExit")


class _AsyncGenValue:
    def __init__(self, value):
        self.value = value


class _AsyncGeneratorOperation:
    """Drive one async-generator operation through the await protocol."""

    def __init__(self, generator, method, args=()):
        self.generator = generator
        self.method = method
        self.args = args

    def __await__(self):
        send_value = None
        first = True
        while True:
            try:
                if first:
                    first = False
                    if self.method == "send":
                        result = self.generator.send(self.args[0])
                    elif self.method == "throw":
                        result = self.generator.throw(*self.args)
                    else:
                        result = self.generator.throw(GeneratorExit())
                else:
                    result = self.generator.send(send_value)
            except StopIteration:
                if self.method == "close":
                    return None
                raise StopAsyncIteration
            except GeneratorExit:
                if self.method == "close":
                    return None
                raise
            if self.method == "close":
                if isinstance(result, _AsyncGenValue):
                    # A normal yield during close is different from an
                    # awaitable suspension in a finally block.
                    raise RuntimeError("async generator ignored GeneratorExit")
                send_value = yield result
                continue
            if isinstance(result, _AsyncGenValue):
                return result.value
            # A raw yield here is an awaitable suspension, not an
            # async-generator result.  Let the outer event loop drive it.
            send_value = yield result


class _VMAsyncGenerator(_VMGenerator):
    @property
    def ag_code(self):
        return self.gi_code

    @property
    def ag_frame(self):
        return self.gi_frame

    @property
    def ag_running(self):
        return self.gi_running

    @property
    def ag_await(self):
        return None if self._finished else self._awaitable

    def __aiter__(self):
        return self

    def __anext__(self):
        return _AsyncGeneratorOperation(self, "send", (None,))

    def asend(self, value):
        return _AsyncGeneratorOperation(self, "send", (value,))

    def athrow(self, exc, value=None, traceback=None):
        return _AsyncGeneratorOperation(self, "throw", (exc, value, traceback))

    def aclose(self):
        return _AsyncGeneratorOperation(self, "close")


class _VMCoroutine(_VMGenerator, collections.abc.Coroutine):
    """A coroutine driven by the same suspended-frame machinery as generators."""

    def __await__(self):
        send_value = None
        while True:
            try:
                yielded = self.send(send_value)
            except StopIteration as stopped:
                return stopped.value
            send_value = yield yielded

    @property
    def cr_code(self):
        return self._frame.code

    @property
    def cr_frame(self):
        return None if self._finished else self._frame

    @property
    def cr_running(self):
        return self._running

    @property
    def cr_await(self):
        return None if self._finished else self._awaitable


def execute(code, globals_dict=None, debug=False):
    """Execute a code object with the standalone VM."""
    return VM(debug=debug).run(code, globals_dict)
