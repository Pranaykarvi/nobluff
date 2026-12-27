---
name: deps-check
description: Compares what the code imports with what the project declares, for Python and JavaScript/TypeScript, and asks PyPI and npm whether new packages are real, brand new or one typo away from a popular one. Also covers checking that a function exists in the installed version. Use after code that adds imports or packages, before installing a package an agent suggested, or when the user asks "did you add the dependencies?", "is this package real?", "why ModuleNotFoundError in production?", "does this method exist?" or "which packages are unused?". Not for changing a version (use upgrade-check), vulnerabilities, licences or version conflicts.
---

# Deps Check

Packages fail in three ways: undeclared, declared only for development, or never real. The last is the most dangerous: attackers register invented names.

`DEPS` means `python3 <this skill's folder>/scripts/deps.py`. Run it from the project root. It only reads files; it never installs or runs project code.

## Check a change

1. `DEPS --since main` reports what is new since that ref. Use the commit from before the work, not `HEAD`, once the work is committed. Omit `--since` for a full check.
2. Add `--online` when packages were added. Without it, NOT LOOKED UP means nothing shows they are real. It sends package names to PyPI and npm, so ask first if the names are confidential.
3. Handle each line:
   - **PROBLEM**: not on the registry (listed first), undeclared, a likely typo, or development-only but used in production code. Confirm in the file, then fix the name, declare it, move it, or remove the import. If it says the import is never used, delete it; don't declare it.
   - **CHECK THIS**: the script is unsure. Read the code. "Unused" packages may still be plugins or command-line tools.
4. Run it again. Exit 0: nothing wrong found, though CHECK THIS lines may remain. 1: a problem or registry warning. 2: could not check, which is not a pass.

## Before installing anything

1. `DEPS --vet pypi:NAME npm:NAME`. Installing can run the package's code, so do this first.
2. If the name does not exist, stop. Don't try similar names until one installs. Find the real one in the official docs.
3. If it is new, has few releases or looks like another name, show the user the facts and let them decide.
4. A clean result only means the registry data looks normal. Confirm on the project page that it does what you need.

## Calls that don't exist

A real package can still lack the function you remember. Check the installed copy:

- Python: `python -c "import inspect, PKG; print(PKG.__file__, inspect.signature(PKG.func))"`, and `python -m pip show PKG` for the version.
- JavaScript: `npm ls PKG`, then `node -p "Object.keys(require('PKG'))"`, or search the `.d.ts` files in `node_modules/PKG`.

**Which environment?** The one that runs the app: `.venv`, `poetry run`, `uv run` or its container. With no virtual environment, `python` may find another project's copy. Print `sys.executable` and compare the version with the lock file. If they differ or it is missing, call it unchecked; don't install it to find out.

**`**kwargs` proves nothing.** `inspect.signature` accepts any keyword there. Follow the call with `inspect.getsource` to the function that names the arguments: `requests.get` leads to `requests.Session.request`. If that is unclear, call it against something harmless, such as a local test server or temp file, and confirm the option has an effect. Some libraries silently ignore unknown ones.

Do this for every call new to this codebase.

## Ways to fool yourself

- Declaring every reported name to quiet the report. That turns an invented import into an invented dependency.
- Wrapping an import in try/except. It then moves to "optional imports, not declared". Read that line.
- Moving a file into `tests/` or `scripts/`, where rules are looser.

## Report

Give the command, ref, files read, each problem with file and line, packages added with first release date and release count, and anything not read, compared or looked up.

## Limits

Notebooks and names built at run time are not read. Rare Python import names are matched by similarity and may be reported wrongly. Optional integrations without a try/except show as problems. Versions are not compared.
