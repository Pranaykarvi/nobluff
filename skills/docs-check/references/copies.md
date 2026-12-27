# What the temporary copies leave out

The script says in one line each what it left out. Options:

| Left out | Why | To change it |
|---|---|---|
| Links that point outside the project | Code in the copy could write to your real files through them | Put the needed files inside the project |
| `.env`, `.env.*` and `.envrc`, except `.example`, `.sample` and `.template` | They hold real passwords and addresses | `--with-env-file` |
| Shell variables that look like logins or live services (names with KEY, TOKEN, SECRET, PASSWORD; `DATABASE_URL`, `PG*`, `REDIS_*`; addresses holding a password) | The code under test should not reach live systems by accident | `--env NAME=VALUE` for a test value, `--keep-env NAME` to pass yours on |
| Shell variables that name a real data file outside the project | The code would write to the real file | `--env NAME=VALUE` with a test file |
| Pipes, sockets, devices | Reading one can hang | |

Other variables that hold the project's path are pointed at the copy.

**"NAME is used by this project and was left out".** Pass a test value with `--env NAME=test`. If the output of a run names a variable that was left out, the result is exit 2, could not check, whatever else happened.

Prefer `--env` with a made-up or test value. Ask the user before `--with-env-file` or `--keep-env`.

**Size.** The script stops with exit 2 when the copies need over 2 GB or half the free disk, and names the biggest part. Pass `--leave-out PATH` to skip a folder, or `--big` to go ahead.

**Dependency folders are the real ones.** Examples run with the project's own virtual environment. Never run an install in the copy, such as `npm install` or `pip install`: it would change the real folder.

**Not a sandbox.** Code in the copy can still use the network, services on this machine and files named by full path. Ask before running anything that could change a shared database.

Key files such as `.pem`, `.npmrc` and `credentials*` are left out too, and `--with-env-file` doesn't bring them. `node_modules` is linked.

**Examples that are never run**, only listed: those that install, delete, move, rename or publish something, use sudo or the network, start other programs, or name an absolute or `..` path outside the project. Read them against the code yourself.

`--show-env` lists every variable that was left out. `--keep-file PATH` copies one file that would be left out as a possible secret; check first that it is only test data.
