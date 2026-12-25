"""Compatibility decoder for callers that pass a raw Python code object.

Generated programs do not include this module.  They receive an already
encoded per-build ISA bundle from :mod:`vm.vm` instead.
"""


def prepare(code):
    """Return ``(ISA, code_references, root_reference)`` for a raw code object."""
    from vm.runtime import ISA, make_code_refs
    from vm.vm import _make_isa, _strip_python_bytecode

    mapping, bundle = _make_isa(code, seed=0)
    references = make_code_refs(_strip_python_bytecode(code), bundle)
    return ISA(mapping), references, references[()]
