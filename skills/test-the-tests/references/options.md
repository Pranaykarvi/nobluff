# Options for copying and for the test environment

## What is copied

Each job gets its own copy.

| Left out | To change it |
|---|---|
| Links whose target is outside the project | No option. Copy the needed files into the project, or create them in the script that runs |
| Files with logins: `.env*` and `*.env` (not examples), `.netrc`, `.pgpass`, `.pypirc`, `id_rsa` and similar, `.npmrc` with a token | `--with-env-file` |
| Variables that look like credentials or live services, or hold a login | `--env NAME=VALUE` for a test value, or `--keep-env NAME` |
| Variables that name a data file or SQLite database outside the project | `--env NAME=VALUE` with a test file |
| `.git`, `.nobluff`, caches, pipes, sockets and devices | No option |

The script prints the names it left out, never the values. A line such as "PAYMENT_API_KEY is used by this project and was left out" matters most: give it a test value. If a run fails and its output names a variable that was left out, the result is "could not check" and not a bug. Prefer `--env`. Ask the user before `--with-env-file` or `--keep-env`: the code then gets their real credentials.

Variables that hold the project's path, such as `PATH` entries, point at the copy instead. Links inside the project stay links and point into the copy. Submodules are copied.

`HOME` is an empty temporary folder, so code can't read or change your real `~/.config` and the like. Tool managers and download caches (nvm, pyenv, cargo, pip, npm and others) are still found in the real one. `--keep-home` passes on the real home; ask the user first.

If the project is installed with `pip install -e`, imports are pointed at the copy. Where that can't work, the script stops and says "installed in editable mode": use an environment without that install.

On macOS, a process that detaches itself completely can outlive the run.

`node_modules` and virtual environments (any folder with a `pyvenv.cfg`) are links to the user's real folders. Workspace packages inside `node_modules` point into the copy. Never install, build or edit inside these folders.

Files to break must be inside the project. A path or link that leads outside is refused. In the test command, a full path into the project is changed to the copy.

## Too big

Over 2 GB in total, or over half the free disk, it stops and names the biggest folder.

- `--leave-out data` skips a folder the tests don't need. Repeat as needed.
- `--jobs 1` makes one copy.
- `--big` goes ahead anyway.

## What gets broken

- Comparisons, arithmetic, `&&`, `||`, `??`, `!`, true and false, whole numbers, `return` values and statements that are only a call.
- Outside Python and JavaScript, `return` changes only when a zero value is obvious.
- `console` calls are never dropped. Code inside strings, such as SQL, is never broken.
- Syntax is checked with `node` for JavaScript and, on versions that can strip types, for `.ts`. Otherwise compile errors are recognised in the test output.
