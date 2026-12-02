"""
Shared tree-sitter based Java AST parsing for the project-memory indexer.

Every registry builder (manifest_indexer, feign_registry, kafka_registry,
schema_registry, config_tracker, test_coverage) should call parse_file()
instead of doing its own filesystem walk + read_text() + regex scan. Each
file is parsed exactly once per process; the parsed result is cached by
resolved path so repeated lookups (e.g. schema_registry looking up one
entity file at a time) are O(1).
"""

import os
from pathlib import Path
from typing import Dict, List, Optional, Union

import tree_sitter
import tree_sitter_language_pack as tslp

_LANGUAGE = tslp.get_language("java")
_PARSER = tslp.get_parser("java")

TYPE_DECL_KINDS = (
    "class_declaration",
    "interface_declaration",
    "enum_declaration",
    "record_declaration",
    "annotation_type_declaration",
)

_CACHE: Dict[str, "ParsedJavaFile"] = {}


def parse_file(path: Union[str, Path]) -> Optional["ParsedJavaFile"]:
    """Parse a .java file once and cache the result by resolved path."""
    key = str(Path(path).resolve())
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    try:
        source = Path(path).read_bytes()
    except OSError:
        return None

    tree = _PARSER.parse(source)
    parsed = ParsedJavaFile(Path(path), source, tree)
    _CACHE[key] = parsed
    return parsed


def clear_cache():
    """Drop all cached parses. Mainly useful for tests / re-indexing runs."""
    _CACHE.clear()


def cache_size() -> int:
    return len(_CACHE)


def _text(source: bytes, node: tree_sitter.Node) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="ignore")


def _find_child_by_type(node: tree_sitter.Node, type_name: str):
    for c in node.children:
        if c.type == type_name:
            return c
    return None


def _find_children_by_type(node: tree_sitter.Node, type_name: str):
    return [c for c in node.children if c.type == type_name]


class AnnotationInfo:
    """A single @Annotation(...) usage."""

    __slots__ = ("name", "args")

    def __init__(self, name: str, args: dict):
        self.name = name  # bare name, no leading '@'
        self.args = args  # {"key": "value"} / {"_positional": "value"} / {} / {"key": [values]}

    def __repr__(self):
        return f"AnnotationInfo({self.name!r}, {self.args!r})"


class FieldInfo:
    __slots__ = ("name", "type", "modifiers", "annotations", "initializer")

    def __init__(self, name, type_str, modifiers, annotations, initializer):
        self.name = name
        self.type = type_str
        self.modifiers = modifiers  # list[str], e.g. ["private", "static", "final"]
        self.annotations = annotations  # list[AnnotationInfo]
        self.initializer = initializer  # str | None (raw source text of the RHS)

    def annotation_names(self) -> List[str]:
        return [a.name for a in self.annotations]

    def has_annotation(self, name: str) -> bool:
        return any(a.name == name for a in self.annotations)

    def annotation(self, name: str) -> Optional[AnnotationInfo]:
        for a in self.annotations:
            if a.name == name:
                return a
        return None

    def is_static(self) -> bool:
        return "static" in self.modifiers

    def is_final(self) -> bool:
        return "final" in self.modifiers


class ParamInfo:
    __slots__ = ("name", "type", "annotations")

    def __init__(self, name, type_str, annotations):
        self.name = name
        self.type = type_str
        self.annotations = annotations


class MethodInfo:
    __slots__ = ("name", "return_type", "params", "modifiers", "annotations", "has_body")

    def __init__(self, name, return_type, params, modifiers, annotations, has_body):
        self.name = name
        self.return_type = return_type
        self.params = params  # list[ParamInfo]
        self.modifiers = modifiers
        self.annotations = annotations  # list[AnnotationInfo]
        self.has_body = has_body

    def annotation_names(self) -> List[str]:
        return [a.name for a in self.annotations]

    def has_annotation(self, name: str) -> bool:
        return any(a.name == name for a in self.annotations)

    def annotation(self, name: str) -> Optional[AnnotationInfo]:
        for a in self.annotations:
            if a.name == name:
                return a
        return None

    def params_str(self) -> str:
        return ", ".join(f"{p.type} {p.name}" for p in self.params)

    def signature(self) -> str:
        return f"{self.name}({self.params_str()})"


class MethodCallInfo:
    __slots__ = ("method_name", "args")

    def __init__(self, method_name, args):
        self.method_name = method_name
        self.args = args  # list[str] raw source text of each argument expression


class ParsedJavaFile:
    def __init__(self, path: Path, source: bytes, tree: tree_sitter.Tree):
        self.path = path
        self.source = source
        self.tree = tree
        self.root = tree.root_node
        self._package = None
        self._package_computed = False
        self._imports = None
        self._top_level_types = None
        self._primary_type = None
        self._string_literals = None

    # ---- text helper ----
    def text(self, node: tree_sitter.Node) -> str:
        return _text(self.source, node)

    # ---- package / imports ----
    @property
    def package(self) -> str:
        if not self._package_computed:
            self._package_computed = True
            self._package = ""
            for child in self.root.children:
                if child.type == "package_declaration":
                    for c in child.children:
                        if c.type in ("scoped_identifier", "identifier"):
                            self._package = self.text(c)
                            break
                    break
        return self._package

    @property
    def imports(self) -> List[str]:
        if self._imports is None:
            result = []
            for child in self.root.children:
                if child.type == "import_declaration":
                    for c in child.children:
                        if c.type in ("scoped_identifier", "identifier"):
                            result.append(self.text(c))
                            break
            self._imports = result
        return self._imports

    # ---- type declarations ----
    @property
    def top_level_types(self) -> List[tree_sitter.Node]:
        if self._top_level_types is None:
            self._top_level_types = [
                c for c in self.root.children if c.type in TYPE_DECL_KINDS
            ]
        return self._top_level_types

    @property
    def primary_type(self) -> Optional[tree_sitter.Node]:
        """The type declaration matching the file's stem, else the first
        top-level type declaration. Mirrors the old convention of treating
        one Java file == one public top-level class named after the file."""
        if self._primary_type is None:
            types = self.top_level_types
            if not types:
                return None
            stem = self.path.stem
            for t in types:
                if self._type_name(t) == stem:
                    self._primary_type = t
                    return self._primary_type
            self._primary_type = types[0]
        return self._primary_type

    def _type_name(self, type_node: tree_sitter.Node) -> str:
        name_node = type_node.child_by_field_name("name")
        if name_node is not None:
            return self.text(name_node)
        for c in type_node.children:
            if c.type == "identifier":
                return self.text(c)
        return ""

    @property
    def class_name(self) -> str:
        pt = self.primary_type
        return self._type_name(pt) if pt is not None else self.path.stem

    @property
    def class_kind(self) -> str:
        pt = self.primary_type
        if pt is None:
            return ""
        return {
            "class_declaration": "class",
            "interface_declaration": "interface",
            "enum_declaration": "enum",
            "record_declaration": "record",
            "annotation_type_declaration": "annotation",
        }.get(pt.type, "")

    @property
    def extends(self) -> Optional[str]:
        """Single superclass for a `class ... extends X` declaration.
        For interfaces (which can extend multiple others), use extends_list."""
        pt = self.primary_type
        if pt is None:
            return None
        superclass = _find_child_by_type(pt, "superclass")
        if superclass is None:
            return None
        for c in superclass.children:
            if c.type in ("type_identifier", "generic_type", "scoped_type_identifier"):
                return self.text(c)
        return None

    @property
    def extends_list(self) -> List[str]:
        """All types this class/interface extends. Classes have at most one
        (from `superclass`); interfaces can extend several (from
        `extends_interfaces`, e.g. `interface X extends JpaRepository<Y, Z>`)."""
        pt = self.primary_type
        if pt is None:
            return []
        single = self.extends
        if single is not None:
            return [single]
        extends_ifaces = _find_child_by_type(pt, "extends_interfaces")
        if extends_ifaces is None:
            return []
        type_list = _find_child_by_type(extends_ifaces, "type_list")
        if type_list is None:
            return []
        return [
            self.text(c)
            for c in type_list.children
            if c.type in ("type_identifier", "generic_type", "scoped_type_identifier")
        ]

    @property
    def implements(self) -> List[str]:
        """Interfaces a *class* implements (`class X implements Y, Z`)."""
        pt = self.primary_type
        if pt is None:
            return []
        super_ifaces = _find_child_by_type(pt, "super_interfaces")
        if super_ifaces is None:
            return []
        type_list = _find_child_by_type(super_ifaces, "type_list")
        if type_list is None:
            return []
        return [
            self.text(c)
            for c in type_list.children
            if c.type in ("type_identifier", "generic_type", "scoped_type_identifier")
        ]

    # ---- annotations ----
    def _parse_annotation_node(self, ann_node: tree_sitter.Node) -> AnnotationInfo:
        name = ""
        args = {}
        for c in ann_node.children:
            if c.type == "identifier":
                name = self.text(c)
            elif c.type == "scoped_identifier":
                name = self.text(c).split(".")[-1]
            elif c.type == "annotation_argument_list":
                args = self._parse_annotation_args(c)
        return AnnotationInfo(name, args)

    def _parse_annotation_args(self, arg_list_node: tree_sitter.Node) -> dict:
        args = {}
        children = [c for c in arg_list_node.children if c.type not in ("(", ")", ",")]
        for c in children:
            if c.type == "element_value_pair":
                key_node = _find_child_by_type(c, "identifier")
                key = self.text(key_node) if key_node is not None else ""
                value_node = None
                for gc in c.children:
                    if gc.type not in ("identifier", "="):
                        value_node = gc
                        break
                args[key] = self._extract_value(value_node) if value_node is not None else None
            else:
                # bare positional argument, e.g. @FeignClient("service-name")
                args["_positional"] = self._extract_value(c)
        return args

    def _extract_value(self, node: tree_sitter.Node):
        if node is None:
            return None
        if node.type == "string_literal":
            frag = _find_child_by_type(node, "string_fragment")
            return self.text(frag) if frag is not None else self.text(node).strip('"')
        if node.type == "element_value_array_initializer":
            values = []
            for c in node.children:
                if c.type in ("(", ")", "{", "}", ","):
                    continue
                values.append(self._extract_value(c))
            return values
        if node.type in ("annotation", "marker_annotation"):
            # nested annotation value, e.g. @Table(indexes = {@Index(...), ...})
            ann = self._parse_annotation_node(node)
            return {"name": ann.name, "args": ann.args}
        # class literal, enum constant, identifier, etc: return raw text
        return self.text(node)

    def _annotations_of(self, decl_node: tree_sitter.Node) -> List[AnnotationInfo]:
        modifiers = _find_child_by_type(decl_node, "modifiers")
        if modifiers is None:
            return []
        result = []
        for c in modifiers.children:
            if c.type in ("annotation", "marker_annotation"):
                result.append(self._parse_annotation_node(c))
        return result

    def _modifiers_of(self, decl_node: tree_sitter.Node) -> List[str]:
        modifiers = _find_child_by_type(decl_node, "modifiers")
        if modifiers is None:
            return []
        return [c.type for c in modifiers.children if c.type not in ("annotation", "marker_annotation")]

    @property
    def class_annotations(self) -> List[AnnotationInfo]:
        pt = self.primary_type
        return self._annotations_of(pt) if pt is not None else []

    def class_annotation_names(self) -> List[str]:
        return [a.name for a in self.class_annotations]

    def has_class_annotation(self, name: str) -> bool:
        return any(a.name == name for a in self.class_annotations)

    def class_annotation(self, name: str) -> Optional[AnnotationInfo]:
        for a in self.class_annotations:
            if a.name == name:
                return a
        return None

    def all_annotation_names(self) -> List[str]:
        """Every distinct annotation name anywhere in the file (class, field,
        method, param level) - mirrors the old whole-file `@Foo in content`
        regex check, but without false positives from comments/strings."""
        names = set()
        for a in self.class_annotations:
            names.add(a.name)
        for f in self.fields:
            names.update(f.annotation_names())
        for m in self.methods:
            names.update(m.annotation_names())
        return sorted(names)

    def has_annotation_anywhere(self, name: str) -> bool:
        if self.has_class_annotation(name):
            return True
        if any(f.has_annotation(name) for f in self.fields):
            return True
        if any(m.has_annotation(name) for m in self.methods):
            return True
        return False

    # ---- fields ----
    @property
    def fields(self) -> List[FieldInfo]:
        pt = self.primary_type
        if pt is None:
            return []
        body = _find_child_by_type(pt, "class_body") or _find_child_by_type(pt, "interface_body")
        if body is None:
            return []
        result = []
        for c in body.children:
            if c.type != "field_declaration":
                continue
            annotations = self._annotations_of(c)
            modifiers = self._modifiers_of(c)
            type_node = None
            for gc in c.children:
                if gc.type in (
                    "type_identifier", "generic_type", "array_type",
                    "integral_type", "floating_point_type", "boolean_type", "scoped_type_identifier",
                ):
                    type_node = gc
                    break
            type_str = self.text(type_node) if type_node is not None else ""
            for gc in c.children:
                if gc.type != "variable_declarator":
                    continue
                name_node = _find_child_by_type(gc, "identifier")
                name = self.text(name_node) if name_node is not None else ""
                initializer = None
                found_eq = False
                for vc in gc.children:
                    if vc.type == "=":
                        found_eq = True
                        continue
                    if found_eq:
                        initializer = self.text(vc)
                result.append(FieldInfo(name, type_str, modifiers, annotations, initializer))
        return result

    def field(self, name: str) -> Optional[FieldInfo]:
        for f in self.fields:
            if f.name == name:
                return f
        return None

    # ---- methods ----
    @property
    def methods(self) -> List[MethodInfo]:
        pt = self.primary_type
        if pt is None:
            return []
        body = _find_child_by_type(pt, "class_body") or _find_child_by_type(pt, "interface_body")
        if body is None:
            return []
        result = []
        for c in body.children:
            if c.type != "method_declaration":
                continue
            annotations = self._annotations_of(c)
            modifiers = self._modifiers_of(c)

            return_type_node = None
            for gc in c.children:
                if gc.type in (
                    "void_type", "type_identifier", "generic_type", "array_type",
                    "integral_type", "floating_point_type", "boolean_type", "scoped_type_identifier",
                ):
                    return_type_node = gc
                    break
            return_type = self.text(return_type_node) if return_type_node is not None else ""

            name_node = c.child_by_field_name("name")
            name = self.text(name_node) if name_node is not None else ""

            params_node = _find_child_by_type(c, "formal_parameters")
            params = []
            if params_node is not None:
                for pc in params_node.children:
                    if pc.type not in ("formal_parameter", "spread_parameter"):
                        continue
                    p_annotations = self._annotations_of(pc)
                    p_type_node = None
                    for ppc in pc.children:
                        if ppc.type in (
                            "type_identifier", "generic_type", "array_type",
                            "integral_type", "floating_point_type", "boolean_type", "scoped_type_identifier",
                        ):
                            p_type_node = ppc
                            break
                    p_type = self.text(p_type_node) if p_type_node is not None else ""
                    p_name_node = pc.child_by_field_name("name")
                    p_name = self.text(p_name_node) if p_name_node is not None else ""
                    params.append(ParamInfo(p_name, p_type, p_annotations))

            has_body = _find_child_by_type(c, "block") is not None
            result.append(MethodInfo(name, return_type, params, modifiers, annotations, has_body))
        return result

    def method(self, name: str) -> Optional[MethodInfo]:
        for m in self.methods:
            if m.name == name:
                return m
        return None

    # ---- flat, whole-file scans (kept minimal on purpose) ----
    @property
    def string_literals(self) -> List[str]:
        """Every string literal fragment in the file - candidate list for
        callers that need to scan for topic names / config values without
        caring which construct they came from."""
        if self._string_literals is None:
            result = []

            def walk(node):
                if node.type == "string_fragment":
                    result.append(_text(self.source, node))
                    return
                for c in node.children:
                    walk(c)

            walk(self.root)
            self._string_literals = result
        return self._string_literals

    def method_invocations(self, method_name: str) -> List[MethodCallInfo]:
        """Find all `x.method_name(args...)` calls anywhere in the file."""
        result = []

        def walk(node):
            if node.type == "method_invocation":
                name_node = node.child_by_field_name("name")
                if name_node is not None and self.text(name_node) == method_name:
                    args_node = node.child_by_field_name("arguments")
                    args = []
                    if args_node is not None:
                        for c in args_node.children:
                            if c.type in ("(", ")", ","):
                                continue
                            args.append(self.text(c))
                    result.append(MethodCallInfo(method_name, args))
            for c in node.children:
                walk(c)

        walk(self.root)
        return result

    def has_text(self, needle: str) -> bool:
        """Cheap whole-source substring check, for callers migrating a
        simple `"Foo" in content` regex check that isn't annotation-shaped."""
        return needle in self.source.decode("utf-8", errors="ignore")
