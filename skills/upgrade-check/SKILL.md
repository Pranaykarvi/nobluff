---
name: upgrade-check
description: Checks whether this project can safely move one Python or npm package from version A to B, and what its users will see. Finds every use of the package, compares those names in both versions, runs the project's own calls on both with awkward inputs, and can run the tests on both. Use before merging a Dependabot or Renovate PR, or when the user says "it's only a minor version bump", "is it safe to upgrade X?", "will this update break us?" or "bump the dependencies". Not for security advisories or unused packages (use deps-check), or for the project's own API changes (use api-diff).
---

# Upgrade Check

A version number is the author's opinion. Check what this project calls.

`UP` means `python3 <this skill's folder>/scripts/upgradecheck.py`, run from the project root. Versions go in temp folders. It never installs or edits anything.

1. **Name both versions.** The old one is what production runs: read the lock file. Take one package at a time.
2. **Run it.**
   - `UP humanize --old installed --new ./humanize-4.14.0-py3-none-any.whl --test "pytest -q"`
   - `UP @acme/fmt --old git:../fmt@v1.2.0 --new git:../fmt@v1.3.0`
   - `UP humanize --old 4.9.0 --new 4.14.0 --fetch` downloads both and missing dependencies. No install scripts run. Ask first.

   Prefer built packages. A git tag may lack generated files and translations, which hides differences.
   **Both versions' code runs here.** Cases run without network or secrets. Tests can reach the network and services on this machine. Neither is a sandbox: use a container for a package you don't trust. `.env` files, links out of the project and credential-like variables are left out and named. If tests need one, read `references/copies.md`. Never run installs in the copy.
3. **Put real inputs in.** `UP ... --write-cases .nobluff/upgrade_cases.py` (`.mjs` for npm) saves the generated cases. Replace `ANY` with values from fixtures, forms and logs. For your own functions that wrap the package, add `exact('where', 'app.views.invoice', args(None))`: it runs only those values, once. Run again with `--cases FILE`.
4. **Trace each difference** to a page, email, file or API response. Can a user cause that input? When a number changes size, work out which version is right. `--all` shows what was hidden.
5. **Read the changelog with suspicion.** Cover every version in between. `--changelog FILE` prints lines that mention a changed name; a mention is not an explanation. Then sort:
   - **Deliberate:** the notes or the new version's tests describe this exact result.
   - **Side effect:** the notes were read and don't say it. Find the changed line.
   - **Unknown:** never guess that it was intended.

   **Can't get the notes?** Mark every difference Unknown, unless the new version's tests settle it. Report "Release notes not read: [reason]", never "not in the release notes".

   Use `--expect 'regex'` only once the user accepts a difference.
6. **Settle `CHECK THIS` and `NOT COVERED`** by reading both versions' code.
7. **Recommend one:** upgrade, upgrade with a named code change and a test for it, or stay. When staying, pin the version, write why and what would lift it, and check that it still gets security fixes. Apps lock exact versions; libraries exclude only bad ones.

## Ways to fool yourself

- "Tests pass" when they mock the package or never load it.
- Dismissing "just an edge input" without looking for who sends it.
- Ignoring the new dependencies it brings.

## Exit codes

0: no problem found in what was run. 1: something broke or gave a different result. 2: it could not check. A 0 can still have `CHECK THIS` items.

## Report

> **Verdict:** upgrade / upgrade with changes / stay on A, and why, in one line.
> **What your users will see:** place, before, after, who is affected. Silent wrong values first.
> **Must change:** `file:line`, the fix.
> **Also changes:** runtime version, dependencies, deprecations.
> **Not in the release notes:** each side effect, or "Release notes not read".
> **Not checked:** calls, languages, settings, commands.

Never cut the first two or the last.

## Limits

Objects passed between functions are missed. JavaScript and TypeScript are read by pattern. Other installed npm packages keep the old copy. `--fetch` takes wheels only. Speed is not compared.
