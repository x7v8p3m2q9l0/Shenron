"""Put Shenron's offline dependency bundle on ``sys.path``.

The command-line entry point calls :func:`activate` before importing Black or
pystyle.  In addition to preferring the bundle, this removes user and other
installed site-package directories from the import search.  Standard-library
paths and the repository itself are retained.
"""

import os
import site
import sys


def _real(path):
    return os.path.realpath(os.path.abspath(path or os.getcwd()))


def _within(path, directory):
    try:
        return os.path.commonpath((path, directory)) == directory
    except ValueError:
        return False


def _user_site_directories():
    try:
        value = site.getusersitepackages()
    except (AttributeError, OSError):
        return ()
    if isinstance(value, str):
        value = (value,)
    return tuple(_real(path) for path in value)


def activate(root=None):
    """Activate the repository bundle and return its absolute path.

    ``root`` is normally the directory containing ``shenron.py``.  Keeping this
    function independent of the current working directory makes ``python -I
    /path/to/shenron.py`` work without PYTHONPATH.
    """
    if root is None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    root = _real(root)
    bundle = _real(os.path.join(root, "vendor", "site-packages"))
    if not os.path.isdir(bundle):
        raise RuntimeError("Shenron's offline dependency bundle is missing: %s" % bundle)

    user_sites = _user_site_directories()
    retained = []
    for entry in sys.path:
        path = _real(entry)
        if any(_within(path, user_site) for user_site in user_sites):
            continue
        # Do not let an installed Black/pystyle or one of its dependencies
        # satisfy an import.  The bundle above is the only site-packages tree
        # needed by the command-line application.
        if os.path.basename(path).lower() in {"site-packages", "dist-packages"}:
            if path != bundle:
                continue
        if path in {root, bundle}:
            continue
        retained.append(entry)

    sys.path[:] = [bundle, root] + retained
    return bundle
