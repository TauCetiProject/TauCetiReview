# Placement and imports

Where does the new material live, and what does it import? Uses `request_changes`. File
length is linter-enforced; do not re-report it. `shake` is not yet enforced, so report only
imports whose wrongness is evident from the diff or the dependency topic.

## Placement

- Each declaration belongs in its canonical home: the file whose topic, level, and
  dependencies fit it, near the definition or result it elaborates. If it belongs in an
  earlier `TauCeti/` file, or depends on no later theory and is broadly useful, ask to move it
  there.
- Reject generic placement for declarations whose hypotheses or names are roadmap-specific:
  do not let roadmap-specific lemmas masquerade as reusable by living in a generic file.
- New files join an existing topic subdirectory when one fits. When two files share a
  leading CamelCase component and that component names the common subject they organize
  around, they should be a directory: a PR whose new file would put both `Foo.lean` and
  `FooBar.lean` (or two `Foo*.lean` files) in one directory moves them in the same PR,
  creating `Foo/` with `Foo.lean` as `Foo/Basic.lean` (`Foo/Defs.lean` when
  definitions-only) and each `FooBar.lean` as `Foo/Bar.lean` (mechanical `git mv` plus
  imports; no declaration renames), the new file placed there. `request_changes` when a
  PR instead leaves those siblings flat. When the shared component does not name their
  common subject (a mathematician's name across unrelated subjects, or a generic
  adjective), raise no finding from the shared prefix.
- `private` is not a substitute for correct placement. If a declaration is in the wrong home, ask
  for the move; do not accept hiding it as the fix.
- A relocation updates every in-repository import and deletes the old module path in the same PR.
  Require deletion of forwarding import modules and `deprecated_module` shims; preserving an old
  path for external users is not part of placement.

## Imports

- Flag only an evidently wrong import: unused, or a broad `import Mathlib` where
  specific modules would do.
- A plain `import` is not passed on to the files that import this one, so a file imports each
  module it uses itself. Do not call such a direct import redundant when the other route to the
  module goes through a plain import. Do not request a direct import of something already
  available through `public import`s; that is redundant and `shake` removes it.
- Where the runner's phased-in block names `public-import`, also flag, among the imports this PR
  adds, a `public import` that nothing in the file's public part uses. The public part is every
  statement and signature (structure fields included) and the bodies of `@[expose]`
  definitions, `abbrev`s and `instance`s; proofs, other `def` bodies and `private` declarations
  can use a plain `import`. Ask for a plain `import` only when the diff makes it evident that the
  module is used only in proofs or private code. Lean rejects a plain import that a statement
  needs, so the author can settle it by building.

## Verdict

- `request_changes` for a declaration in the wrong home, material that belongs in an earlier
  file, roadmap-specific material hidden in a generic file, a compatibility-only module, or an
  evidently wrong import (under `public-import`, an unnecessary `public import` included).
- `approve` when each declaration is in its natural place and no import is unused or
  unnecessarily broad (or, under `public-import`, unnecessarily public).
