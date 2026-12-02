"""Transpile a Jinja2 template into a Python type-checking stub.

The stub is never executed. It exercises every expression the template uses so a
type checker can validate variable, attribute, and item access against the
declared context. Jinja still renders the template at runtime, unchanged. Each emitted
line carries a ``# L<n>`` marker back to its source line in the template.
"""

from __future__ import annotations

import ast
import contextvars
import keyword
from collections import Counter
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from jinja2 import Environment, TemplateSyntaxError, nodes

from types_for_jinja import components, filters
from types_for_jinja.config import EXTENSIONS, Config, Syntax
from types_for_jinja.emit import flat_name, relative_module
from types_for_jinja.header import TemplateHeader, header_errors, parse_defs, parse_header
from types_for_jinja.resolve import resolve_template, search_paths

_CMP_OPS = {
    'eq': '==',
    'ne': '!=',
    'lt': '<',
    'lteq': '<=',
    'gt': '>',
    'gteq': '>=',
    'in': 'in',
    'notin': 'not in',
}


_ANY = '_TJAny'
"""What an untyped header name is annotated as; the preamble imports ``Any`` under this alias."""

_DEFAULT_FILTERS = frozenset({'default', 'd'})
"""Filters that accept a missing value instead of raising, ``StrictUndefined`` included."""

_BOUND: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar('_tj_bound_names', default=frozenset())

_MAPPINGS: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar('_tj_mapping_names', default=frozenset())

_MAPPING_TYPES = frozenset({'DefaultDict', 'Dict', 'Mapping', 'MutableMapping', 'OrderedDict', 'defaultdict', 'dict'})
_DICT_METHODS = frozenset(dir(dict))

JINJA_GLOBALS = ('cycler', 'joiner', 'lipsum', 'namespace')
"""Globals Jinja puts in every Environment, which are otherwise undefined variables.

Declared only when a template names one, so a project free to declare its own ``namespace``
under ``[tool.types_for_jinja]`` is not fighting a duplicate binding.
"""

MacroTypes = dict[int, dict[str, str]]
"""Declared parameter types for each ``{% macro %}``, keyed by the macro's line number."""


@dataclass(frozen=True)
class _Emit:
    """What the emitters need beyond the node itself: declared types and how to reach other files."""

    macro_types: MacroTypes
    search_dirs: list[Path]
    env: Environment
    syntax: Syntax
    seen: frozenset[Path] = frozenset()
    # Header params, configured globals, and Jinja's own globals: visible in every nested stub.
    ambient: frozenset[str] = frozenset()
    # Imports from included templates stay outside ``_render``, whose body layout dedents.
    included_imports: list[Line] = field(default_factory=list)


def macro_defs(source: str, tree: nodes.Template, syntax: Syntax | None = None) -> tuple[MacroTypes, list[str]]:
    """Bind each ``{#def #}`` block inside a macro body to that macro.

    A block belongs to the closest macro that starts at or before it and still encloses
    it, so a macro nested in another macro claims its own block. Returns the per-macro
    parameter types and the imports those blocks declare.
    """
    macros = sorted(tree.find_all(nodes.Macro), key=lambda node: node.lineno)
    types: MacroTypes = {}
    imports: list[str] = []
    for block in parse_defs(source, syntax):
        owner = next(
            (
                macro
                for macro in reversed(macros)
                if macro.lineno <= block.lineno <= deepest_line(macro) and macro.lineno not in types
            ),
            None,
        )
        if owner is None:
            continue
        types[owner.lineno] = {param.name: param.annotation or _ANY for param in block.params}
        imports.extend(block.imports)
    return types, imports


def build_environment(syntax: Syntax, extensions: list[str] | None = None) -> Environment:
    """A parsing-only Environment honouring a project's delimiters and declared extensions.

    An extension has to be loaded for Jinja to accept the tags it adds, so a template using
    ``{% trans %}`` or ``{% do %}`` fails to parse until the project declares it.
    """
    return Environment(
        autoescape=True,
        extensions=[f'jinja2.ext.{name}' for name in extensions or ()],
        block_start_string=syntax.block_start_string,
        block_end_string=syntax.block_end_string,
        variable_start_string=syntax.variable_start_string,
        variable_end_string=syntax.variable_end_string,
        comment_start_string=syntax.comment_start_string,
        comment_end_string=syntax.comment_end_string,
        line_statement_prefix=syntax.line_statement_prefix,
        line_comment_prefix=syntax.line_comment_prefix,
    )


def deepest_line(node: nodes.Node) -> int:
    """The last line any part of ``node`` occupies; Jinja records no line for a closing tag."""
    return max(
        (child.lineno for child in node.find_all(nodes.Node) if child.lineno),
        default=node.lineno,
    )


def _ident(name: str) -> str:
    """Rename a Jinja variable that collides with a Python keyword (``{% set class = %}``)."""
    return f'_tj_kw_{name}' if keyword.iskeyword(name) else name


class UnsupportedTemplateError(Exception):
    """A Jinja node this v1 transpiler does not model as a typed expression.

    Callers that walk a set of templates must catch this and skip the one template, so a
    single unsupported construct cannot take down a whole run.
    """


@dataclass
class Line:
    """One emitted stub statement and the template line it checks."""

    indent: int
    text: str
    lineno: int
    foreign: bool = False


@dataclass
class GeneratedModule:
    """A transpiled type-checking stub and the context parameters it declares."""

    code: str
    param_names: list[str] = field(default_factory=list)
    lines: list[Line] = field(default_factory=list)
    preamble_len: int = 0


def transpile(
    source: str,
    header: TemplateHeader,
    config: Config | None = None,
    template_path: Path | None = None,
    depth: int = 0,
) -> GeneratedModule:
    """Transpile ``source`` into a Python stub checkable against ``header``'s context.

    ``config`` supplies project-wide Jinja Environment globals (for example
    ``static_url``) so a template that references them is not flagged as undefined.
    ``template_path`` locates the template on disk so ``extends`` / ``import`` /
    ``from import`` references can be resolved against it and ``config.template_dirs``.
    ``depth`` is how far below the output root the stub will sit, which sets the leading dots
    on its relative import of the generated filter signatures.
    """
    config = config or Config()
    env = build_environment(config.syntax, config.extensions)
    tree = env.parse(source)
    macro_types, macro_imports = macro_defs(source, tree, config.syntax)
    ambient = _ambient_names(tree, header, config)
    ctx = _Emit(
        macro_types=macro_types,
        search_dirs=_search_dirs(template_path, config),
        env=env,
        syntax=config.syntax,
        seen=frozenset({template_path.resolve()} if template_path is not None else ()),
        ambient=ambient,
    )
    # Set before ``_split_top_level``: loading a base template emits its macros immediately.
    token = _BOUND.set(ambient | _bindings_in([tree]))
    declared = [*((param.name, param.annotation) for param in header.params), *config.globals]
    mappings = _MAPPINGS.set((_mapping_names(declared) - _bindings_in([tree])) | _dict_literal_names(tree))
    try:
        split = _split_top_level(tree, ctx)
        # Assignments in the extended template are in scope for its expressions.
        widened = _BOUND.set(_BOUND.get() | _bindings_in(split.base_nodes))
        try:
            return _emit_module(
                source=source,
                header=header,
                config=config,
                depth=depth,
                ctx=ctx,
                tree=tree,
                macro_imports=macro_imports,
                split=split,
            )
        finally:
            _BOUND.reset(widened)
    finally:
        _MAPPINGS.reset(mappings)
        _BOUND.reset(token)


def _emit_module(
    *,
    source: str,
    header: TemplateHeader,
    config: Config,
    depth: int,
    ctx: _Emit,
    tree: nodes.Template,
    macro_imports: list[str],
    split: _TopLevel,
) -> GeneratedModule:
    uses, component_defs = _component_uses(source, ctx.search_dirs)
    lines = _preamble(
        header,
        config,
        [*macro_imports, *split.imports, *filter_imports(tree, *split.base_nodes, depth=depth)],
        _jinja_globals(tree, config),
    )
    preamble_len = len(lines)
    lines.extend(_mark_foreign(component_defs, header.lineno))
    lines.extend(split.foreign_defs)
    lines.extend(split.module_defs)

    render_at = len(lines)
    lines.append(Line(0, f'def _render({_signature(header)}) -> None:', header.lineno))
    body: list[Line] = []
    _emit_body(split.render_nodes, body, 1, ctx)
    inherited: list[Line] = []
    _emit_body(split.base_nodes, inherited, 1, ctx)
    # The sidecar cannot see the child module, so its assignments are copied ahead of the parent.
    if inherited:
        body.extend(_exported_assignments(split.render_nodes, split.base_lineno))
    body.extend(_mark_foreign(inherited, split.base_lineno))
    body.extend(Line(1, use.call, use.lineno) for use in uses)
    lines[render_at:render_at] = ctx.included_imports
    body.sort(key=lambda line: line.lineno)
    if not body:
        body.append(Line(1, 'pass', header.lineno))
    lines.extend(body)
    code = '\n'.join(_render_line(line) for line in lines) + '\n'
    return GeneratedModule(
        code=code,
        param_names=[param.name for param in header.params],
        lines=lines,
        preamble_len=preamble_len,
    )


@dataclass
class _TopLevel:
    """A template's top level, sorted into what defines names and what gets rendered."""

    module_defs: list[Line] = field(default_factory=list)
    render_nodes: list[nodes.Node] = field(default_factory=list)
    base_nodes: list[nodes.Node] = field(default_factory=list)
    foreign_defs: list[Line] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)
    base_lineno: int = 1


def _split_top_level(tree: nodes.Template, ctx: _Emit) -> _TopLevel:
    split = _TopLevel()
    for node in tree.body:
        match node:
            case nodes.Macro():
                _emit_macro(node, split.module_defs, ctx)
                _emit_nested_imports(node.body, ctx, split.foreign_defs, split.imports)
            case nodes.Extends():
                defs: list[Line] = []
                split.base_nodes.extend(_load_base_nodes(node, ctx, defs, split.imports))
                split.foreign_defs.extend(_mark_foreign(defs, node.lineno))
                split.base_lineno = node.lineno
            case nodes.FromImport():
                defs = []
                _emit_from_import(node, ctx, defs, split.imports)
                split.foreign_defs.extend(_mark_foreign(defs, node.lineno))
            case nodes.Import():
                defs = []
                _emit_import(node, ctx, defs, split.imports)
                split.foreign_defs.extend(_mark_foreign(defs, node.lineno))
            case _:
                split.render_nodes.append(node)
                _emit_nested_imports([node], ctx, split.foreign_defs, split.imports)
    return split


def _signature(header: TemplateHeader) -> str:
    return ', '.join(param.annotated(_ANY) for param in header.params)


def _jinja_globals(tree: nodes.Template, config: Config) -> list[str]:
    """Jinja's own globals this template names, minus any the project already declares."""
    declared = {name for name, _ in config.globals}
    used = {node.name for node in tree.find_all(nodes.Name)}
    return [name for name in JINJA_GLOBALS if name in used and name not in declared]


def _preamble(
    header: TemplateHeader,
    config: Config,
    extra_imports: list[str],
    jinja_globals: list[str] | None = None,
) -> list[Line]:
    param_names = {param.name for param in header.params}
    declared = _unique([*header.imports, *config.imports, *extra_imports])
    lines = [Line(0, imp, header.lineno) for imp in declared]
    lines.extend(
        [
            Line(0, 'from typing import Any as _TJAny', header.lineno),
            Line(0, 'def _tj_any(*args: _TJAny, **kwargs: _TJAny) -> _TJAny: ...', header.lineno),
            Line(0, '_tj_loop: _TJAny', header.lineno),
            Line(0, '_tj_default: _TJAny = _tj_any()', header.lineno),
            Line(0, '_: _TJAny', header.lineno),
        ]
    )
    lines.extend(
        Line(0, f'{name}: {type_str}', header.lineno) for name, type_str in config.globals if name not in param_names
    )
    declared_globals = {name for name, _ in config.globals}
    injected = [*_extension_globals(config), *(jinja_globals or ())]
    lines.extend(
        Line(0, f'{name}: _TJAny', header.lineno)
        for name in dict.fromkeys(injected)
        if name not in param_names and name not in declared_globals
    )
    return lines


def _extension_globals(config: Config) -> list[str]:
    """Names a declared extension injects, which are otherwise undefined variables.

    Enabling i18n gives a template ``_``, ``gettext``, and the rest without the project ever
    naming them, so declaring the extension has to declare them too.
    """
    return [name for extension in config.extensions for name in EXTENSIONS[extension]]


def _unique(items: list[str]) -> list[str]:
    """Drop repeats while keeping the first occurrence, so a shared import is emitted once."""
    return list(dict.fromkeys(items))


def _exported_assignments(render_nodes: list[nodes.Node], lineno: int) -> list[Line]:
    """Top-level ``{% set %}``s as foreign lines; one nested in ``{% if %}`` is not seen."""
    exported: list[Line] = []
    for node in render_nodes:
        if isinstance(node, nodes.Assign):
            _emit_assign(node, exported, 1)
    return _mark_foreign(exported, lineno)


def _mark_foreign(lines: list[Line], lineno: int) -> list[Line]:
    """Flag lines that came from another template and re-stamp them to the tag that pulled them in.

    Their own line numbers belong to a file the reader is not looking at, so an error in a
    base or included template is reported against the ``{% extends %}`` or ``{% include %}``
    that brought it here.
    """
    return [replace(line, foreign=True, lineno=lineno) for line in lines]


def _component_uses(source: str, search_dirs: list[Path]) -> tuple[list[components.Use], list[Line]]:
    """Pair each resolvable JinjaX component tag with the signature it is checked against.

    A tag whose component cannot be found is dropped rather than guessed at, so a project that
    registers components through a catalog prefix keeps checking everything else.
    """
    resolved: list[components.Use] = []
    defs: list[Line] = []
    seen: set[str] = set()
    for use in components.find_uses(source):
        component = components.resolve_component(use.tag, search_dirs)
        if component is None:
            continue
        resolved.append(use)
        if use.callable_name not in seen:
            seen.add(use.callable_name)
            defs.append(Line(0, components.signature(use, component, _ANY), use.lineno))
    return resolved, defs


def _search_dirs(template_path: Path | None, config: Config) -> list[Path]:
    dirs = [Path(template_path).parent] if template_path is not None else []
    dirs.extend(search_paths(config.template_dirs))
    return dirs


def _render_line(line: Line) -> str:
    prefix = '    ' * line.indent
    marker = f'  # L{line.lineno}' if line.lineno else ''
    return f'{prefix}{line.text}{marker}'


def _emit_body(body: list[nodes.Node], out: list[Line], indent: int, ctx: _Emit) -> None:
    for node in body:
        _emit_node(node, out, indent, ctx)


def _emit_node(node: nodes.Node, out: list[Line], indent: int, ctx: _Emit) -> None:  # ruff:ignore[complex-structure, too-many-branches]
    match node:
        case nodes.Output():
            for child in node.nodes:
                if not isinstance(child, nodes.TemplateData):
                    _emit_expr_check(child, out, indent)
        case nodes.For():
            _emit_for(node, out, indent, ctx)
        case nodes.If():
            _emit_if(node, out, indent, ctx)
        case nodes.Assign():
            _emit_assign(node, out, indent)
        case nodes.AssignBlock():
            _emit_assign_block(node, out, indent, ctx)
        case nodes.FilterBlock():
            _emit_body(node.body, out, indent, ctx)
        case nodes.Scope() | nodes.Block():
            _emit_body(node.body, out, indent, ctx)
        case nodes.With():
            _emit_with(node, out, indent, ctx)
        case nodes.CallBlock():
            _emit_expr_check(node.call, out, indent)
            out.extend(Line(indent, f'{_ident(arg.name)} = _tj_any()', node.lineno) for arg in node.args)
            with _scoped(_BOUND.get() | {arg.name for arg in node.args}):
                _emit_body(node.body, out, indent, ctx)
        case nodes.Include():
            _emit_include(node, out, indent, ctx)
        case nodes.Macro():
            _emit_macro(node, out, ctx, indent=indent)
        case _:
            _emit_fallback_names(node, out, indent)


def _emit_for(node: nodes.For, out: list[Line], indent: int, ctx: _Emit) -> None:
    target = _target(node.target)
    iterable = _iter_expr(node.iter, out, indent)
    out.append(Line(indent, f'for {target} in {iterable}:', node.lineno))
    inner: list[Line] = [Line(indent + 1, 'loop = _tj_loop', node.lineno)]
    _emit_body(node.body, inner, indent + 1, ctx)
    out.extend(inner)
    if node.else_:
        out.append(Line(indent, 'if True:', node.lineno))
        _emit_block(node.else_, out, indent, node.lineno, ctx)


def _emit_if(node: nodes.If, out: list[Line], indent: int, ctx: _Emit) -> None:
    out.append(Line(indent, f'if {_cond(node.test, out, indent)}:', node.lineno))
    _emit_block(node.body, out, indent, node.lineno, ctx)
    for elif_node in node.elif_:
        out.append(Line(indent, f'elif {_cond(elif_node.test, out, indent)}:', elif_node.lineno))
        _emit_block(elif_node.body, out, indent, elif_node.lineno, ctx)
    if node.else_:
        # Jinja tracks no line for `{% else %}` itself, and stamping it with the `if`'s own
        # line would tie it for that line's position in the later global line-number sort,
        # stranding the if-branch's own (later-lined) body after it. Anything already
        # emitted here is provably earlier in template order, so its highest line number is
        # always a safe lower bound.
        else_lineno = max((line.lineno for line in out), default=node.lineno)
        out.append(Line(indent, 'else:', else_lineno))
        _emit_block(node.else_, out, indent, else_lineno, ctx)


def _emit_block(body: list[nodes.Node], out: list[Line], indent: int, lineno: int, ctx: _Emit) -> None:
    inner: list[Line] = []
    _emit_body(body, inner, indent + 1, ctx)
    if not inner:
        inner.append(Line(indent + 1, 'pass', lineno))
    out.extend(inner)


def _emit_assign(node: nodes.Assign, out: list[Line], indent: int) -> None:
    target = _target(node.target)
    try:
        value = _expr(node.node)
    except UnsupportedTemplateError:
        _emit_fallback_names(node.node, out, indent)
        value = 'None'
    out.append(Line(indent, f'{target} = {value}', node.lineno))


def _emit_assign_block(node: nodes.AssignBlock, out: list[Line], indent: int, ctx: _Emit) -> None:
    value = "''" if node.filter is None else '_tj_any()'
    out.append(Line(indent, f'{_target(node.target)} = {value}', node.lineno))
    _emit_body(node.body, out, indent, ctx)


def _emit_with(node: nodes.With, out: list[Line], indent: int, ctx: _Emit) -> None:
    for target, value in zip(node.targets, node.values, strict=False):
        name = _target(target)
        try:
            rendered = _expr(value)
        except UnsupportedTemplateError:
            _emit_fallback_names(value, out, indent)
            rendered = 'None'
        out.append(Line(indent, f'{name} = {rendered}', node.lineno))
    _emit_body(node.body, out, indent, ctx)


def _macro_params(node: nodes.Macro, macro_types: MacroTypes, *, caller: bool = False) -> str:
    """Render the macro's parameter list, annotated from its own ``{#def #}`` block.

    An undeclared parameter stays unannotated so the checker infers it rather than
    reporting every use of it.
    """
    declared = macro_types.get(node.lineno, {})
    offset = len(node.args) - len(node.defaults)
    params = [
        _macro_param(_ident(arg.name), declared.get(arg.name), defaulted=index >= offset)
        for index, arg in enumerate(node.args)
    ]
    if caller:
        params.extend(['*', f'caller: {_ANY} = _tj_default'])
    return ', '.join(params)


def _macro_param(name: str, type_str: str | None, *, defaulted: bool) -> str:
    if type_str is None:
        return f'{name}=_tj_default' if defaulted else name
    return f'{name}: {type_str} = _tj_default' if defaulted else f'{name}: {type_str}'


def _emit_macro(
    node: nodes.Macro,
    out: list[Line],
    ctx: _Emit,
    *,
    indent: int = 0,
    alias: str | None = None,
) -> None:
    name = alias or node.name
    signature = _macro_params(node, ctx.macro_types, caller=_calls_caller(node))
    out.append(Line(indent, f'def {name}({signature}) -> _TJAny:', node.lineno))
    inner: list[Line] = []
    declared = ctx.macro_types.get(node.lineno, {}).items()
    own = _mapping_names(declared) - _bindings_in(node.body)
    token = _MAPPINGS.set((_MAPPINGS.get() - {arg.name for arg in node.args}) | own)
    try:
        with _scoped(_BOUND.get() | {arg.name for arg in node.args} | {'caller'}):
            _emit_body(node.body, inner, indent + 1, ctx)
    finally:
        _MAPPINGS.reset(token)
    if not inner:
        inner.append(Line(indent + 1, 'pass', node.lineno))
    out.extend(inner)


def _calls_caller(node: nodes.Macro) -> bool:
    return any(name.name == 'caller' for name in node.find_all(nodes.Name))


def _emit_macro_stub(
    node: nodes.Macro,
    out: list[Line],
    indent: int,
    ctx: _Emit,
    *,
    alias: str | None = None,
) -> None:
    name = alias or node.name
    out.append(Line(indent, f'def {name}({_macro_params(node, ctx.macro_types)}) -> _TJAny: ...', node.lineno))


def _const_str(node: nodes.Node) -> str | None:
    return node.value if isinstance(node, nodes.Const) and isinstance(node.value, str) else None


@dataclass(frozen=True)
class _ForeignMacros:
    """Macros defined in another template, with the parameter types that template declares."""

    macros: dict[str, nodes.Macro]
    types: MacroTypes
    imports: list[str]


def _load_macros(template: nodes.Node, ctx: _Emit) -> _ForeignMacros | None:
    loaded = _load_template(template, ctx)
    if loaded is None:
        return None
    types, imports = macro_defs(loaded.source, loaded.tree, ctx.syntax)
    return _ForeignMacros(
        macros={child.name: child for child in loaded.tree.body if isinstance(child, nodes.Macro)},
        types=types,
        imports=imports,
    )


def _load_base_nodes(
    node: nodes.Extends,
    ctx: _Emit,
    module_defs: list[Line],
    imports: list[str],
) -> list[nodes.Node]:
    """Collect the nodes a base template contributes, walking the whole ``extends`` chain.

    ``seen`` breaks a cycle, so a template that (directly or not) extends itself stops
    instead of recursing forever.
    """
    loaded = _load_template(node.template, ctx)
    if loaded is None:
        return []
    base_types, base_imports = macro_defs(loaded.source, loaded.tree, ctx.syntax)
    imports.extend(base_imports)
    base_ctx = replace(ctx, macro_types=base_types, seen=loaded.seen)
    top_level: list[nodes.Node] = []
    for child in loaded.tree.body:
        if isinstance(child, nodes.Macro):
            _emit_macro(child, module_defs, base_ctx)
            _emit_nested_imports(child.body, base_ctx, module_defs, imports)
        elif isinstance(child, nodes.Extends):
            top_level.extend(_load_base_nodes(child, base_ctx, module_defs, imports))
        elif isinstance(child, nodes.Import):
            _emit_import(child, base_ctx, module_defs, imports)
        elif isinstance(child, nodes.FromImport):
            _emit_from_import(child, base_ctx, module_defs, imports)
        elif not isinstance(child, nodes.Block):
            top_level.append(child)
            _emit_nested_imports([child], base_ctx, module_defs, imports)
    return top_level


def _emit_include(node: nodes.Include, out: list[Line], indent: int, ctx: _Emit) -> None:
    """Check an ``{% include %}`` as a call, since Jinja shares the includer's scope with it.

    A typed include already names exactly what it needs from that scope, in its own
    ``{#def #}`` header: that header becomes a checked function's signature, and the call
    site (emitted locally, at the include's own position) passes the includer's own names
    for each declared parameter. A name the include needs and the includer never bound is
    now a real error at the include tag, not a silent pass through a sidecar no local name
    reaches. An untyped include (no header) falls back to sharing raw, unchecked context,
    since there is nothing to build a signature from.
    """
    loaded = _load_template(node.template, ctx)
    if loaded is None:
        return
    header = parse_header(loaded.source, ctx.syntax)
    if header is None or header_errors(header):
        _emit_untyped_include(node, loaded, out, indent, ctx)
        return
    # No leading underscore: the sidecar reaches the aligned stub through `import *`, which
    # skips underscore-prefixed names, so a `_tj_`-style name here would never be visible
    # at the call site below.
    name = f'tj_include_{flat_name(Path(_const_str(node.template) or "include"))}'
    include_ctx = replace(ctx, seen=loaded.seen)
    # +1 on every indent here: this content still has to pass through the same "inside
    # def _render(...):" unwrap every other emitted line does before it reaches the sidecar
    # (see _unwrap_render), so it has to start one level deep like everything else, not at
    # the module level it will actually land at.
    body: list[Line] = [Line(1, imp, node.lineno) for imp in header.imports]
    body.append(Line(1, f'def {name}({_signature(header)}) -> None:', node.lineno))
    # depth=0: the sidecar this lands in always sits at the output root (see _sidecar).
    # The included body is its own function: only its header, bindings, and ambient names are in scope.
    include_names = ctx.ambient | {param.name for param in header.params} | _bindings_in([loaded.tree])
    with _scoped(include_names):
        inner: list[Line] = [Line(2, imp, node.lineno) for imp in filter_imports(loaded.tree, depth=0)]
        top_level = [child for child in loaded.tree.body if not isinstance(child, nodes.Extends)]
        _emit_included_imports(top_level, include_ctx, node.lineno)
        _emit_body(top_level, inner, 2, include_ctx)
    if not inner:
        inner.append(Line(2, 'pass', node.lineno))
    body.extend(inner)
    out.extend(_mark_foreign(body, node.lineno))
    # A bare call, not `_ = ...`: the function is declared `-> None`, and mypy's
    # func-returns-value flags assigning a None-returning call's result even to `_`.
    call_args = ', '.join(f'{param.name}={param.name}' for param in header.params)
    out.append(Line(indent, f'{name}({call_args})', node.lineno))


def _emit_untyped_include(
    node: nodes.Include,
    loaded: _LoadedTemplate,
    out: list[Line],
    indent: int,
    ctx: _Emit,
) -> None:
    types, _ = macro_defs(loaded.source, loaded.tree, ctx.syntax)
    body = [child for child in loaded.tree.body if not isinstance(child, nodes.Extends)]
    inner: list[Line] = []
    included = replace(ctx, macro_types=types, seen=loaded.seen)
    _emit_included_imports(body, included, node.lineno)
    with _scoped(_BOUND.get() | _bindings_in(body)):
        _emit_body(body, inner, indent, included)
    out.extend(_mark_foreign(inner, node.lineno))


@dataclass(frozen=True)
class _LoadedTemplate:
    """Another template's parsed body, and the chain that reached it."""

    source: str
    tree: nodes.Template
    seen: frozenset[Path]


def _load_template(reference: nodes.Node, ctx: _Emit) -> _LoadedTemplate | None:
    ref = _const_str(reference)
    if ref is None:
        return None
    resolved = resolve_template(ref, ctx.search_dirs)
    if resolved is None:
        return None
    path, source = resolved
    if path.resolve() in ctx.seen:
        return None
    try:
        tree = ctx.env.parse(source)
    except TemplateSyntaxError:
        return None
    return _LoadedTemplate(source=source, tree=tree, seen=ctx.seen | {path.resolve()})


def _emit_included_imports(nodes: list[nodes.Node], ctx: _Emit, lineno: int) -> None:
    """Bind imports from an included template, whose body is copied into this stub."""
    defs: list[Line] = []
    found: list[str] = []
    _emit_nested_imports(nodes, ctx, defs, found)
    ctx.included_imports.extend(_mark_foreign([Line(0, text, lineno) for text in _unique(found)], lineno))
    ctx.included_imports.extend(_mark_foreign(defs, lineno))


def _emit_nested_imports(
    roots: list[nodes.Node],
    ctx: _Emit,
    module_defs: list[Line],
    imports: list[str],
) -> None:
    """Bind macros imported from inside a block, branch, or macro, which the body walker drops."""
    for root in roots:
        _emit_imports_under(root, ctx, module_defs, imports)


def _emit_imports_under(
    node: nodes.Node,
    ctx: _Emit,
    module_defs: list[Line],
    imports: list[str],
) -> None:
    defs: list[Line] = []
    match node:
        case nodes.Import():
            _emit_import(node, ctx, defs, imports)
            module_defs.extend(_mark_foreign(defs, node.lineno))
        case nodes.FromImport():
            _emit_from_import(node, ctx, defs, imports)
            module_defs.extend(_mark_foreign(defs, node.lineno))
    for child in node.iter_child_nodes():
        _emit_imports_under(child, ctx, module_defs, imports)


def _emit_from_import(
    node: nodes.FromImport,
    ctx: _Emit,
    module_defs: list[Line],
    imports: list[str],
) -> None:
    loaded = _load_macros(node.template, ctx)
    if loaded is None or not loaded.macros:
        return
    imports.extend(loaded.imports)
    for entry in node.names:
        name, alias = entry if isinstance(entry, tuple) else (entry, entry)
        macro = loaded.macros.get(name)
        if macro is not None:
            _emit_macro_stub(macro, module_defs, 0, replace(ctx, macro_types=loaded.types), alias=alias)


def _emit_import(
    node: nodes.Import,
    ctx: _Emit,
    module_defs: list[Line],
    imports: list[str],
) -> None:
    loaded = _load_macros(node.template, ctx)
    if loaded is None:
        return
    imports.extend(loaded.imports)
    cls = f'_TJNS_{node.target}'
    module_defs.append(Line(0, f'class {cls}:', node.lineno))
    if not loaded.macros:
        module_defs.append(Line(1, 'pass', node.lineno))
    for macro in loaded.macros.values():
        module_defs.append(Line(1, '@staticmethod', macro.lineno))
        _emit_macro_stub(macro, module_defs, 1, replace(ctx, macro_types=loaded.types))
    module_defs.append(Line(0, f'{node.target} = {cls}', node.lineno))


def _emit_expr_check(expr: nodes.Node, out: list[Line], indent: int) -> None:
    try:
        rendered = _expr(expr)
    except UnsupportedTemplateError:
        _emit_fallback_names(expr, out, indent)
        return
    out.append(Line(indent, f'_ = {rendered}', expr.lineno))


def _emit_fallback_names(node: nodes.Node, out: list[Line], indent: int) -> None:
    for attr in node.find_all(nodes.Getattr):
        try:
            rendered = _expr(attr)
        except UnsupportedTemplateError:
            continue
        out.append(Line(indent, f'_ = {rendered}', attr.lineno))
    out.extend(
        Line(indent, f'_ = {_ident(name.name)}', name.lineno)
        for name in node.find_all(nodes.Name)
        if name.ctx == 'load'
    )


def _cond(node: nodes.Node, out: list[Line], indent: int) -> str:
    try:
        return _expr(node)
    except UnsupportedTemplateError:
        _emit_fallback_names(node, out, indent)
        return 'True'


def _iter_expr(node: nodes.Node, out: list[Line], indent: int) -> str:
    try:
        return _expr(node)
    except UnsupportedTemplateError:
        _emit_fallback_names(node, out, indent)
        return '[]'


def _target(node: nodes.Node) -> str:
    match node:
        case nodes.Name():
            return _ident(node.name)
        case nodes.Tuple():
            return ', '.join(_target(item) for item in node.items)
        case nodes.NSRef():
            return f'{_ident(node.name)}.{node.attr}'
        case _:
            raise UnsupportedTemplateError(type(node).__name__)


def _expr(node: nodes.Node) -> str:  # ruff:ignore[complex-structure, too-many-return-statements, too-many-branches]
    match node:
        case nodes.Name() if node.ctx == 'load':
            return _ident(node.name)
        case nodes.Const():
            return repr(node.value)
        case nodes.Getattr() if _is_mapping_key(node):
            return f'{_expr(node.node)}[{node.attr!r}]'
        case nodes.Getattr():
            return f'{_expr(node.node)}.{node.attr}'
        case nodes.Getitem():
            return f'{_expr(node.node)}[{_expr(node.arg)}]'
        case nodes.Filter() | nodes.Test():
            if node.node is None:
                raise UnsupportedTemplateError(type(node).__name__)
            return _filtered(node)
        case nodes.Slice():
            return _slice(node)
        case nodes.Compare():
            return _compare(node)
        case nodes.CondExpr():
            expr2 = _expr(node.expr2) if node.expr2 is not None else 'None'
            return f'({_expr(node.expr1)} if {_expr(node.test)} else {expr2})'
        case nodes.Concat():
            return '(' + ' + '.join(f'str({_expr(child)})' for child in node.nodes) + ')'
        case nodes.Tuple():
            inner = ', '.join(_expr(item) for item in node.items)
            return f'({inner},)' if len(node.items) == 1 else f'({inner})'
        case nodes.List():
            return '[' + ', '.join(_expr(item) for item in node.items) + ']'
        case nodes.Dict():
            return '{' + ', '.join(f'{_expr(p.key)}: {_expr(p.value)}' for p in node.items) + '}'
        case nodes.Call():
            return _call(node)
        case nodes.BinExpr():
            return f'({_expr(node.left)} {node.operator} {_expr(node.right)})'
        case nodes.UnaryExpr():
            sep = ' ' if node.operator[-1].isalpha() else ''
            return f'({node.operator}{sep}{_expr(node.node)})'
        case _:
            raise UnsupportedTemplateError(type(node).__name__)


def _is_mapping_key(node: nodes.Getattr) -> bool:
    return (
        isinstance(node.node, nodes.Name)
        and node.node.name in _MAPPINGS.get()
        and node.attr not in _DICT_METHODS
    )


def _mapping_names(declared: Iterable[tuple[str, str | None]]) -> frozenset[str]:
    return frozenset(name for name, annotation in declared if annotation and _is_mapping_annotation(annotation))


def _is_mapping_annotation(annotation: str) -> bool:
    try:
        tree = ast.parse(annotation, mode='eval').body
    except SyntaxError:
        return False
    base = tree.value if isinstance(tree, ast.Subscript) else tree
    name = base.attr if isinstance(base, ast.Attribute) else base.id if isinstance(base, ast.Name) else None
    return name in _MAPPING_TYPES


def _compare(node: nodes.Compare) -> str:
    parts = [_expr(node.expr)]
    for operand in node.ops:
        py_op = _CMP_OPS.get(operand.op)
        if py_op is None:
            raise UnsupportedTemplateError(operand.op)
        parts.append(f'{py_op} {_expr(operand.expr)}')
    return '(' + ' '.join(parts) + ')'


def _call(node: nodes.Call) -> str:
    if isinstance(node.node, nodes.Name) and node.node.name == 'super' and 'super' not in _BOUND.get():
        return '_tj_any()'
    args = [_expr(arg) for arg in node.args]
    args.extend(f'{kw.key}={_expr(kw.value)}' for kw in node.kwargs)
    return f'{_expr(node.node)}(' + ', '.join(args) + ')'


def _ambient_names(tree: nodes.Template, header: TemplateHeader, config: Config) -> frozenset[str]:
    """Names the generated module binds for the whole template, not inside one block."""
    names = {param.name for param in header.params}
    names.update(name for name, _ in config.globals)
    names.update(_extension_globals(config))
    names.update(_jinja_globals(tree, config))
    return frozenset(names)


def _bindings_in(roots: list[nodes.Node]) -> frozenset[str]:
    """Every name ``roots`` bind: assignments, loop targets, macros, and imports."""
    names: set[str] = set()
    for root in roots:
        names.update(_binding_names(root))
        for node in root.find_all(nodes.Node):
            names.update(_binding_names(node))
    return frozenset(names)


def _dict_literal_names(tree: nodes.Template) -> frozenset[str]:
    counts = Counter(name for node in tree.find_all(nodes.Node) for name in _binding_names(node))
    return frozenset(
        node.target.name
        for node in tree.find_all(nodes.Assign)
        if isinstance(node.target, nodes.Name) and isinstance(node.node, nodes.Dict) and counts[node.target.name] == 1
    )


def _binding_names(node: nodes.Node) -> list[str]:
    match node:
        case nodes.Assign() | nodes.AssignBlock() | nodes.For():
            return _stored_names(node.target)
        case nodes.With():
            return [name for target in node.targets for name in _stored_names(target)]
        case nodes.Macro():
            return [node.name, *(arg.name for arg in node.args)]
        case nodes.Import():
            return [node.target]
        case nodes.FromImport():
            return [entry[1] if isinstance(entry, tuple) else entry for entry in node.names]
        case _:
            return []


def _stored_names(target: nodes.Node) -> list[str]:
    match target:
        case nodes.Name():
            return [target.name]
        case nodes.Tuple() | nodes.List():
            return [name for item in target.items for name in _stored_names(item)]
        case _:
            return []


@contextmanager
def _scoped(names: frozenset[str]) -> Generator[None, None, None]:
    """Bind ``names`` for the duration of one nested emit."""
    token = _BOUND.set(names)
    try:
        yield
    finally:
        _BOUND.reset(token)


def _filtered(node: nodes.Filter | nodes.Test) -> str:
    """Apply a filter or test as a call, using its declared signature when there is one."""
    if node.node is None:
        raise UnsupportedTemplateError(type(node).__name__)
    if _is_none_test(node):
        return f'({_expr(node.node)} is None)'
    softened = _soft_default(node)
    if softened is not None:
        return _softened_default(softened)
    args = [_expr(node.node)]
    args.extend(_expr(arg) for arg in node.args)
    args.extend(f'{kw.key}={_expr(kw.value)}' for kw in node.kwargs)
    return f'{_filter_callable(node)}(' + ', '.join(args) + ')'


def _is_none_test(node: nodes.Node) -> bool:
    """``is none``, which has a Python spelling the checker narrows on."""
    return isinstance(node, nodes.Test) and node.name == 'none' and not node.args and not node.kwargs


def _soft_default(node: nodes.Node) -> nodes.Filter | None:
    """A ``default``/``d`` on a bare unbound name, which Jinja accepts even under ``StrictUndefined``."""
    if not isinstance(node, nodes.Filter) or node.name not in _DEFAULT_FILTERS:
        return None
    value = node.node
    if isinstance(value, nodes.Name) and value.ctx == 'load' and value.name not in _BOUND.get():
        return node
    return None


def _softened_default(node: nodes.Filter) -> str:
    """The default argument, which is the value of ``default`` for an unbound name."""
    positional = [_expr(arg) for arg in node.args]
    value = positional[0] if positional else "''"
    checked = positional[1:]
    for kw in node.kwargs:
        rendered = _expr(kw.value)
        if not positional and kw.key == 'default_value':
            value = rendered
        else:
            checked.append(rendered)
    if not checked:
        return value
    # Indexing keeps the default argument's type for the whole expression.
    return f'({value}, {", ".join(checked)})[0]'


def _filter_callable(node: nodes.Filter | nodes.Test) -> str:
    if isinstance(node, nodes.Test):
        return filters.TEST_STUB
    return filters.stub_name(node.name) if node.name in filters.RETURNS else '_tj_any'


def filter_imports(*trees: nodes.Node, depth: int = 0) -> list[str]:
    """The names a stub must import from the generated filter module.

    Takes every tree contributing statements to the stub, not just the template's own:
    a base template pulled in through ``extends`` can apply a filter the child never
    names, and that import would otherwise go missing from the child's preamble.
    """
    used: set[str] = set()
    for tree in trees:
        used.update(
            filters.stub_name(node.name)
            for node in tree.find_all(nodes.Filter)
            if node.node is not None and node.name in filters.RETURNS and _soft_default(node) is None
        )
        if any(not _is_none_test(node) for node in tree.find_all(nodes.Test)):
            used.add(filters.TEST_STUB)
    module = relative_module(filters.MODULE_NAME, depth)
    return [f'from {module} import {", ".join(sorted(used))}'] if used else []


def _slice(node: nodes.Slice) -> str:
    start = _expr(node.start) if node.start is not None else ''
    stop = _expr(node.stop) if node.stop is not None else ''
    if node.step is not None:
        return f'{start}:{stop}:{_expr(node.step)}'
    return f'{start}:{stop}'
