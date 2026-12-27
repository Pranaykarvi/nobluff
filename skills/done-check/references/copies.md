# What goes into the temporary copies

`guard --run-old` makes up to two copies of the whole repository. The options below go on `guard`. `lock` and `run` make no copy: they run your checks in the real project folder, with your real home folder, and take only `--env` and `--keep-env`.

| Left out | To change it |
|---|---|
| Links whose target is outside the project | No option. Copy the needed files into the project, or create them in the script that runs |
| Files with logins: `.env*` and `*.env` (not examples), `.netrc`, `.pgpass`, `.pypirc`, `id_rsa` and other private keys, `.npmrc` with a token. Keys that git tracks inside a test or fixture folder are copied | `--keep-file PATH` for one, `--with-env-file` for all |
| Variables that look like credentials or live services, or hold a login | `--env NAME=VALUE` for a test value, or `--keep-env NAME` |
| Variables that name a data file or SQLite database outside the project | `--env NAME=VALUE` with a test file |
| `.git`, `.nobluff`, caches, pipes, sockets and devices | No option |

Of the variables it left out, the script prints the number and names those that the project's own code uses, never the values. `--show-env` lists them all. A line such as "PAYMENT_API_KEY is used by this project and was left out" matters most: give it a test value. If a run fails and its output names a variable that was left out, the result is "could not check" and not a bug. Prefer `--env`. Ask the user before `--with-env-file` or `--keep-env`: the code then gets their real credentials.

Variables that hold the project's path, such as `PATH` entries, point at the copy instead. Links inside the project stay links and point into the copy. Submodules are copied.

`HOME` is an empty temporary folder, so code can't read or change your real `~/.config` and the like. Tool managers and download caches (nvm, pyenv, cargo, pip, npm and others) are still found in the real one. `--keep-home` passes on the real home; ask the user first.

If the project is installed with `pip install -e`, imports are pointed at the copy. Where that can't work, the script stops and says "installed in editable mode": use an environment without that install.

On macOS, a process that detaches itself completely can outlive the run.

`node_modules` and virtual environments (any folder with a `pyvenv.cfg`) are links to the user's real folders. Workspace packages inside `node_modules` point into the copy. Never install, build or edit inside these folders.

**Size.** The script stops with exit 2 before copying more than 2 GB in total, or more than half the free disk. It names the biggest folder. Use `--leave-out FOLDER` if the code doesn't need it, or `--big` to go ahead.
