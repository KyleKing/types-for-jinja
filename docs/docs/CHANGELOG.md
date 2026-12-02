## Unreleased

### Fix

- **transpile**: read a key on a name set once to a dict literal as item access
- **cli**: say what an unaligned stub costs and how to avoid it
- **transpile**: read a dict key written as an attribute as item access
- **cli**: report a missing path instead of raising
- **transpile**: bind an undeclared macro default to Any instead of None
- **transpile**: emit the is none test as an identity check so it narrows
- **transpile**: model super() as an untyped call
- **transpile**: bind caller as a keyword parameter so a macro can test it
- **layout**: keep else attached to an if branch that checks nothing
- use Generator for contextmanager return type

### Refactor

- **transpile**: drop a redundant None guard on tests

## 1.1.5 (2026-12-02)

### Fix

- **deps**: raise locked packages past open Dependabot advisories and bump doneram to v3.2.2
- **transpile**: check macro-only files and bind caller, call-block arguments, and block set names
- **transpile**: emit imports from included files in includee as well
- **transpile**: emit imports nested in other directives as well
- make default filter work via tracking of defined names
- emit child-exported assignments before parent-render
- **transpile**: emit imports to extends blocks
- **transpile**: support line-less nodes
- catch bad configuration

### Refactor

- **transpile**: shorten comments from the contributed fixes

## 1.1.4 (2026-09-22)

### Fix

- **transpile**: Emit pass for an empty for-else body
- **deps**: bump gitpython to 3.1.61
- lock pkl for the platforms CI installs on

## 1.1.3 (2026-08-16)

### Fix

- **generate**: skip a template whose header cannot be read

## 1.1.2 (2026-08-16)

### Fix

- **header**: accept a defaulted declaration before an undefaulted one

## 1.1.1 (2026-08-12)

### Fix

- **wrapper**: emit a valid signature for a header with no parameters
- **cli**: count the manifest in the wrapper write total
- **wrapper**: prune the wrappers whose templates are gone
- convert Path to PurePosixPath via as_posix on Windows (#1)

## 1.1.0 (2026-08-05)

### Feat

- **transpile**: check a typed {% include %} as a parameterized call

## 1.0.0 (2026-08-04)

### Feat

- **emit**: mangle templated directory names so Copier and Cookiecutter check
- **cli**: broaden template discovery and default to template_dirs
- **transpile**: check templates that use namespace() and Jinja's globals
- **config**: declare jinja2 extensions so their tags parse
- **components**: check JinjaX component tags against their own header
- **header**: read JinjaX's one-line form, defaults, and untyped names
- **lsp**: resolve members through any Python language server
- **nvim**: mirror stub diagnostics onto the template buffer
- **lsp**: write stubs instead of running a checker
- **cli**: add remap to name templates in checker output
- **generate**: record each stub's template in a manifest
- **generate**: make the stubs check clean under ty, mypy, and pyright
- **lsp**: complete attributes by asking pyright what the type offers
- **lsp**: complete Jinja's own filters, tests, and tags
- support custom Jinja delimiters and package-relative template dirs
- give Jinja's built-in filters and tests real return types
- follow {% include %} context and whole {% extends %} chains
- type macro parameters from a macro's own {#def #} block
- **cli**: add `types-for-jinja wrapper` for typed render call sites
- **lsp**: complete and describe the names a template's typed context provides
- **generate**: write stubs for an existing type checker to pick up
- **layout**: align generated stubs to their template line numbers
- add stable rule codes (TJ###) and inline suppression
- **lsp**: check unsaved buffers live
- **transpile**: model macro bodies and cross-file extends/import context
- **wrapper**: enforce context types at runtime with beartype or pydantic
- **lsp**: add the language server with Neovim integration
- add the pre-commit hook and harden the transpiler
- declare Environment globals and add JSON/SARIF output
- add codegen-first checker spike

### Fix

- **generate**: make stub-to-stub imports resolve without a search path
- **lsp**: prepare the checker cache on first use, not on import
- restore the collapsed {#def #} headers and stop them silently breaking
- **deps**: bump gitpython to 3.1.57
- **tests**: satisfy mypy on the test suite
- **transpile**: rename Jinja variables that collide with Python keywords
- **check**: make the cache directory self-ignoring
- **transpile**: define the Jinja loop variable inside for bodies

### Refactor

- remove the check subcommand and its pyright subprocess
- **transpile**: expose emitted lines and flag cross-file definitions
- split out check_source, Diagnostic, and codes/suppress seams


- rename to types-for-jinja
