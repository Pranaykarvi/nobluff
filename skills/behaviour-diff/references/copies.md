# What goes into the temporary copies

Each version gets its own copy: two of the old and one of the new for the cases, plus one of each for `--old-tests`. The options below go on the same command.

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

If the two versions need different packages, copy the right one in from a local folder with `--setup`, by `$NOBLUFF_REF`. For judging a dependency upgrade itself, use upgrade-check.

**Size.** The script stops with exit 2 before copying more than 2 GB in total, or more than half the free disk. It names the biggest folder. Use `--leave-out FOLDER` if the code doesn't need it, or `--big` to go ahead.

`--show-env` lists every variable that was left out. `--keep-file PATH` copies one file that would be left out as a possible secret; check first that it is only test data.
