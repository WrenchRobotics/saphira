import ast
import importlib
import inspect
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from .production_swap import constants, fit_constructor_call, renamed_settings
from .syntax_tree.production_reference import ProductionReference
from typing import Any, Dict, Iterator, List, Optional, Tuple
from .utils import find_all_alternative_productions
import brom_drake.productions.all as brom_all
NodePath = List[Tuple[str, Optional[int]]]


def _json_literal(value: Any) -> ast.expr:
    """Build the AST of a JSON value (validated scenario values) without parsing any text."""
    if value is None or isinstance(value, bool | int | float | str):
        return ast.Constant(value=value)
    if isinstance(value, list):
        return ast.List(elts=[_json_literal(item) for item in value], ctx=ast.Load())
    if isinstance(value, dict):
        return ast.Dict(
            keys=[ast.Constant(value=str(key)) for key in value],
            values=[_json_literal(item) for item in value.values()],
        )
    raise TypeError(f"Scenario values must be JSON data, not {type(value).__name__}")

from .syntax_tree.cast_call_reference import CastCallReference
from .syntax_tree.cast_member_option import CastMemberOption
from .utils import identify_algorithm_type
from .productions.cast_member_registry import get_alternatives_for_type
from .productions.performer_registry import ROLE_CONSTANTS, ROLE_PARAMETERS
from .syntax_tree.role_argument_reference import RoleArgumentReference

CastTarget = CastCallReference | RoleArgumentReference

#: A module-level flag that a restaged script sets after its production's build call returns.
#: A cast case that fails before setting it could not even be set up (a "cast error"); one that
#: fails after it was set up and then failed in simulation.
CAST_BUILT_FLAG = "__saphira_cast_built__"
#: Where the text of the error that ended a restaged script is kept, on its module
SCRIPT_ERROR = "__saphira_error__"
#: Settings of the tracking productions that cannot be given together
START_SETTINGS = ("start_configuration", "start_offset")


def production_role_names(production_class: type) -> List[str]:
    """The roles brom_drake's catalog lists for ``production_class`` (none if absent)."""
    from brom_drake.productions.catalog import get_production_info

    try:
        return list(get_production_info(production_class.__name__).role_names)
    except Exception:  # not in the catalog, or an older brom_drake
        return []


def production_role_parameters(production_class: type) -> Dict[str, str]:
    """
    The ``easy_cast_and_build`` parameters that take a performer, mapped to the role each one
    fills.

    brom_drake 1.3.3 and later declare this on each production (``role_parameters``, read
    through the catalog). For an older brom_drake, it falls back to the naming convention in
    ``ROLE_PARAMETERS``, keeping only the roles the production lists. A production outside the
    catalog has none, so its ``easy_cast_and_build`` arguments get no role swaps.
    """
    from brom_drake.productions.catalog import get_production_info

    try:
        info = get_production_info(production_class.__name__)
    except Exception:  # not in the catalog
        return {}
    declared = getattr(info, "role_parameters", None)
    if declared is not None:
        return dict(declared)
    roles = set(production_role_names(production_class))
    return {parameter: role for parameter, role in ROLE_PARAMETERS.items() if role in roles}


def _is_production_class_name(name: str) -> bool:
    """Whether brom_drake.productions.all exports a production class by this name."""
    candidate = getattr(brom_all, name, None)
    return isinstance(candidate, type) and issubclass(candidate, brom_all.BaseProduction)

def _import_production_in_ast(tree: ast.AST, name: str, new_name: str) -> None:
    """
    Makes every import of the production called ``name`` also import ``new_name``, in place. No
    statement is added or moved, so paths to the tree's nodes stay valid.
    """

    class AddImport(ast.NodeTransformer):
        def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.AST:
            module = node.module or ""
            if not (module.startswith("brom_drake.productions") or module == "brom_drake.all"):
                return node
            if name not in [alias.asname or alias.name for alias in node.names]:
                return node
            try:
                source = importlib.import_module(module)
            except ImportError:
                return node  # (the script has a way around it, or fails by itself)
            if hasattr(source, new_name):
                if new_name not in [alias.asname or alias.name for alias in node.names]:
                    node.names.append(ast.alias(name=new_name))
                return node
            # (The production's own module, which does not have the other one)
            extra = ast.ImportFrom(
                module="brom_drake.all", names=[ast.alias(name=new_name)], level=0
            )
            return ast.If(test=ast.Constant(True), body=[node, extra], orelse=[])

    AddImport().visit(tree)


def force_watcher_in_ast(tree: ast.AST, production_class: type) -> ast.AST:
    """
    **Description**

    Makes every ``easy_cast_and_build()`` call in the tree build the production with its
    brom_drake watcher on, since Saphira measures a run from what the watcher records.
    ``with_watcher=False`` becomes ``True``, as does a positional value in its place, and a
    call that leaves it out gets ``with_watcher=True`` (brom_drake's default) written out. When
    the call unpacks keyword arguments (``**options``), they are merged into one dict that
    ends with ``'with_watcher': True``, so a value inside them cannot turn it off either. A call
    that unpacks positional arguments (``*args``) up to ``with_watcher``'s place is left as it
    is, since they may already fill it.

    **Arguments**

    tree: ast.AST
        The abstract syntax tree of the restaged file.

    production_class: type
        The production class the file constructs. Its ``easy_cast_and_build`` signature says
        where ``with_watcher`` sits among the positional arguments; a production whose method
        takes no ``with_watcher`` is left as it is.

    **Returns**

    ast.AST
        A copy of the tree with the calls changed.
    """
    out = deepcopy(tree)
    method = getattr(production_class, "easy_cast_and_build", None)
    if method is None:
        return out
    parameters = inspect.signature(method).parameters
    if "with_watcher" not in parameters:
        return out
    positional_names = [
        parameter.name
        for parameter in parameters.values()
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if positional_names and positional_names[0] == "self":
        positional_names = positional_names[1:]
    watcher_index = (
        positional_names.index("with_watcher") if "with_watcher" in positional_names else None
    )

    for node in ast.walk(out):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "easy_cast_and_build"
        ):
            continue

        starred_before = (
            watcher_index is not None
            and any(isinstance(argument, ast.Starred) for argument in node.args[: watcher_index + 1])
        )
        if starred_before:
            # *args may already fill with_watcher's place, so a keyword could clash with it.
            continue
        if watcher_index is not None and len(node.args) > watcher_index:
            # Passed by position: turn it on in place, so later arguments keep their places.
            node.args[watcher_index] = ast.Constant(value=True)
            continue

        node.keywords = [keyword for keyword in node.keywords if keyword.arg != "with_watcher"]
        unpacked = [keyword for keyword in node.keywords if keyword.arg is None]
        if unpacked:
            merged = ast.Dict(
                keys=[None] * len(unpacked) + [ast.Constant(value="with_watcher")],
                values=[keyword.value for keyword in unpacked] + [ast.Constant(value=True)],
            )
            node.keywords = [keyword for keyword in node.keywords if keyword.arg is not None]
            node.keywords.append(ast.keyword(arg=None, value=merged))
        else:
            node.keywords.append(ast.keyword(arg="with_watcher", value=ast.Constant(value=True)))

    return ast.fix_missing_locations(out)


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _own_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    """The nodes in the scope of a function or class: its parameters and body, without the insides
    of functions and classes in it."""
    if not isinstance(scope, ast.ClassDef):
        args = scope.args
        yield from (*args.posonlyargs, *args.args, *args.kwonlyargs)
        yield from (arg for arg in (args.vararg, args.kwarg) if arg is not None)
    body = scope.body if isinstance(scope.body, list) else [scope.body]
    pending = list(body)
    while pending:
        node = pending.pop()
        yield node
        if isinstance(node, ast.comprehension):
            pending.extend([node.iter, *node.ifs])  # its target is the comprehension's own
        elif not isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            pending.extend(ast.iter_child_nodes(node))


def _binds(node: ast.AST, name: str) -> bool:
    """Whether a node makes ``name`` a variable of the scope it is in."""
    if isinstance(node, ast.Name):
        return node.id == name and not isinstance(node.ctx, ast.Load)
    if isinstance(node, ast.arg):
        return node.arg == name
    if isinstance(node, ast.alias):
        return (node.asname or node.name.split(".")[0]) == name
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)):
        return node.name == name
    return False


class BromRestagingManager:
    """
    **Description*

    A transformer for Brom Benchmark data.
    This class is used to transform Brom Benchmark data into a format suitable for analysis.

    **Attributes**

    output_dir: Path
        The directory where the restaged code will be saved.
    """
    # The directory where the restaged code will be saved.
    def __init__(self, output_dir: Path|str):
        if isinstance(output_dir, str):
            output_dir = Path(output_dir)
            
        self.output_dir: Path = output_dir
        #: What the last replace_production_in_ast() had to change in the script's settings; see
        #: saphirapy.production_swap
        self.swap_notes: List[str] = []

    def _iter_nodes_with_paths(self, tree: ast.AST) -> Iterator[Tuple[ast.AST, NodePath]]:
        """
        Depth-first traversal yielding (node, path_from_root) pairs.
        """
        stack: List[Tuple[ast.AST, NodePath]] = [(tree, [])]
        while stack:
            node, path = stack.pop()
            yield node, path

            for field_name, value in ast.iter_fields(node):
                if isinstance(value, list):
                    for index in range(len(value) - 1, -1, -1):
                        child = value[index]
                        if isinstance(child, ast.AST):
                            stack.append((child, path + [(field_name, index)]))
                elif isinstance(value, ast.AST):
                    stack.append((value, path + [(field_name, None)]))

    def _node_at_path(self, tree: ast.AST, path: NodePath) -> ast.AST:
        """
        Resolve a previously captured AST path against a (possibly copied) tree.
        """
        node: ast.AST = tree
        for field_name, index in path:
            value = getattr(node, field_name)
            node = value if index is None else value[index]
        return node

    def find_easy_cast_and_build_calls(self, tree: ast.AST) -> List[CastCallReference]:
        """
        Find the cast members given to supported ``easy_cast_and_build()`` calls in ``tree``, by
        the variable that holds each one (``planner`` in ``planner.plan``). Calls of one production
        that use the same variable are one reference.
        """
        cast_calls: Dict[Any, CastCallReference] = {}

        for node, node_path in self._iter_nodes_with_paths(tree):
            if not isinstance(node, ast.Call):
                continue
            if not isinstance(node.func, ast.Attribute) or node.func.attr != "easy_cast_and_build":
                continue
            if not isinstance(node.func.value, ast.Name) or not node.args:
                continue

            cast_member_arg = node.args[0]
            if not isinstance(cast_member_arg, ast.Attribute):
                continue
            base_variable_name = self._extract_base_variable(cast_member_arg)
            if base_variable_name is None:
                continue

            scope = self._binding_scope(tree, base_variable_name, node_path)
            key = (node.func.value.id, base_variable_name, tuple(scope))
            if key in cast_calls:
                cast_calls[key].other_node_paths.append(node_path)
                continue

            instantiations = self._instantiations_of(tree, base_variable_name, scope)
            if not instantiations:
                continue
            (instantiation_node, instantiation_node_path, algorithm_type), *others = instantiations

            call_kwargs = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
            cast_calls[key] = CastCallReference(
                production_var=node.func.value.id,
                cast_member_arg_index=0,
                cast_member_expr=ast.unparse(cast_member_arg),
                cast_member_type=algorithm_type,
                base_variable_name=base_variable_name,
                instantiation_node=instantiation_node,
                instantiation_node_path=instantiation_node_path,
                call_args=node.args,
                call_kwargs=call_kwargs,
                node=node,
                node_path=node_path,
                other_instantiation_paths=[
                    path for _, path, other_type in others if other_type == algorithm_type
                ],
            )

        return list(cast_calls.values())

    def _instantiations_of(
        self, tree: ast.AST, variable_name: str, scope: NodePath
    ) -> List[Tuple[ast.Assign, NodePath, Optional[str]]]:
        """
        The assignments that construct what the variable of ``scope`` holds, such as
        ``planner = RRTConnectPlanner()``, each with its path and algorithm type. Those of a known
        type come first. Empty if the variable gets its value another way, such as a parameter.
        """
        found = []
        for node, node_path in self._iter_nodes_with_paths(tree):
            if not isinstance(node, ast.Assign) or not any(
                isinstance(target, ast.Name) and target.id == variable_name
                for target in node.targets
            ):
                continue
            class_name = self._extract_class_name_from_instantiation(node)
            if class_name is None or self._binding_scope(tree, variable_name, node_path) != scope:
                continue
            try:
                algorithm_type = identify_algorithm_type(class_name)
            except ValueError:
                algorithm_type = None
            found.append((node, node_path, algorithm_type))
        return sorted(found, key=lambda item: item[2] is None)

    def _extract_base_variable(self, expression: ast.expr) -> Optional[str]:
        """Return the leftmost variable of a name or attribute expression."""
        if isinstance(expression, ast.Name):
            return expression.id
        if isinstance(expression, ast.Attribute):
            return self._extract_base_variable(expression.value)
        return None

    def _find_variable_instantiation(
        self, tree: ast.AST, variable_name: str
    ) -> Tuple[Optional[ast.Assign], Optional[NodePath]]:
        """Return the assignment that defines ``variable_name``, when present."""
        for node, node_path in self._iter_nodes_with_paths(tree):
            if not isinstance(node, ast.Assign):
                continue
            if any(isinstance(target, ast.Name) and target.id == variable_name for target in node.targets):
                return node, node_path
        return None, None

    def _binding_scope(self, tree: ast.AST, name: str, node_path: NodePath) -> NodePath:
        """The path of the function, class or comprehension whose variable ``name`` is at a node,
        by Python's scoping rules, or the module's (empty) path."""
        in_function = False
        for length in range(len(node_path) - 1, 0, -1):
            scope = self._node_at_path(tree, node_path[:length])
            if any(
                _binds(node, name)
                for generator in getattr(scope, "generators", [])
                for node in ast.walk(generator.target)
            ):
                return node_path[:length]
            if not isinstance(scope, (*_FUNCTIONS, ast.ClassDef)) or node_path[length][0] != "body":
                continue
            if isinstance(scope, ast.ClassDef) and in_function:
                continue  # methods do not see their class's variables
            in_function = in_function or isinstance(scope, _FUNCTIONS)
            own = list(_own_nodes(scope))
            if any(isinstance(node, ast.Global) and name in node.names for node in own):
                return []
            if any(isinstance(node, ast.Nonlocal) and name in node.names for node in own):
                continue
            if any(_binds(node, name) for node in own):
                return node_path[:length]
        return []

    def _extract_class_name_from_instantiation(self, assignment: ast.Assign) -> Optional[str]:
        """Return the constructor name for an assignment such as ``planner = Planner()``."""
        if not isinstance(assignment.value, ast.Call):
            return None
        if isinstance(assignment.value.func, ast.Name):
            return assignment.value.func.id
        if isinstance(assignment.value.func, ast.Attribute):
            return assignment.value.func.attr
        return None

    def replace_cast_member_in_ast(
        self,
        tree: ast.AST,
        cast_ref: CastCallReference,
        new_cast_option: CastMemberOption,
    ) -> ast.AST:
        """
        Replace one detected cast member with a registered alternative.

        The alternative is constructed where the script constructs the original, in the same
        variable, so whatever uses the variable gets the alternative. A build call changes only if
        the alternative's method has another name.
        """
        out = deepcopy(tree)
        variable = cast_ref.base_variable_name

        for node_path in (cast_ref.node_path, *cast_ref.other_node_paths):
            call_node = self._node_at_path(out, node_path)
            if not isinstance(call_node, ast.Call):
                raise ValueError("The cast call path no longer resolves to an ast.Call.")
            if cast_ref.cast_member_arg_index >= len(call_node.args):
                raise ValueError("The cast call no longer contains the recorded cast member argument.")
            call_node.args[cast_ref.cast_member_arg_index] = ast.parse(
                replace(new_cast_option, variable_name=variable).cast_member_expression(),
                mode="eval",
            ).body

        instantiation_paths = [cast_ref.instantiation_node_path, *cast_ref.other_instantiation_paths]
        instantiation_nodes = [self._node_at_path(out, path) for path in instantiation_paths]
        if not all(isinstance(node, ast.Assign) for node in instantiation_nodes):
            raise ValueError("The instantiation path no longer resolves to an ast.Assign.")
        old_class_names = [
            self._extract_class_name_from_instantiation(node) for node in instantiation_nodes
        ]
        # Last first: replacing a statement moves the ones after it
        for path in sorted(
            instantiation_paths,
            key=lambda path: [(field, -1 if index is None else index) for field, index in path],
            reverse=True,
        ):
            self._replace_statement_at_path(
                out, path, self._construct_in(self._node_at_path(out, path), variable, new_cast_option)
            )
        self._add_imports_from_option(out, new_cast_option)
        for old_class_name in old_class_names:
            if old_class_name is not None:
                self._remove_unused_import(out, old_class_name)

        return ast.fix_missing_locations(out)

    def _construct_in(
        self, original: ast.Assign, variable: str, option: CastMemberOption
    ) -> List[ast.stmt]:
        """``option``'s instantiation code, with its variable named ``variable``, for the place of
        ``original``. Other variables that ``original`` assigns (``a = planner = ...``) get it too."""
        statements = self._parse_code_to_ast(option.instantiation_code)
        for statement in statements:
            for node in ast.walk(statement):
                if isinstance(node, ast.Name) and node.id == option.variable_name:
                    node.id = variable
        others = [
            target
            for target in original.targets
            if not (isinstance(target, ast.Name) and target.id == variable)
        ]
        if others:
            statements.append(
                ast.Assign(targets=others, value=ast.Name(id=variable, ctx=ast.Load()))
            )
        return statements

    # ---------- performers given for a role ----------

    def find_role_arguments(
        self,
        tree: ast.AST,
        production_classes: Optional[Dict[str, type]] = None,
    ) -> List[RoleArgumentReference]:
        """
        **Description**

        Finds the performers a script gives for its production's roles, so that a
        cast can swap them by role name:

        - an ``easy_cast_and_build()`` argument whose parameter takes a performer, as
          the production declares (``production_role_parameters``), passed by keyword
          or by position, or not passed at all (then a swap adds it by keyword);
        - the performer of a ``fill_role(kRole, performer)`` call.

        Only declared parameters count, so CornellTech1's offline
        ``planning_algorithm`` is never mistaken for an online planner.

        **Arguments**

        tree: ast.AST
            The script's syntax tree.
        production_classes: dict, optional
            Production variable name to class. By default, read from the script.
        """
        if production_classes is None:
            try:
                production_classes = {
                    ref.variable_name: ref.production_class
                    for ref in self.find_production_instances(tree)
                }
            except AssertionError:  # no production imported
                production_classes = {}

        references: List[RoleArgumentReference] = []
        for node, node_path in self._iter_nodes_with_paths(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
            ):
                continue
            production_var = node.func.value.id
            production_class = production_classes.get(production_var)
            if production_class is None:
                continue
            if node.func.attr == "easy_cast_and_build":
                references.extend(
                    self._role_arguments_of_call(tree, node, node_path, production_var, production_class)
                )
            elif node.func.attr == "fill_role" and len(node.args) >= 2:
                role_expr = node.args[0]
                constant = role_expr.attr if isinstance(role_expr, ast.Attribute) else getattr(role_expr, "id", None)
                role = ROLE_CONSTANTS.get(constant)
                if role is None:
                    continue
                references.append(
                    self._role_reference(tree, node, node_path, production_var, role, "fill_role", node.args[1], 1)
                )
        return references

    def _role_arguments_of_call(self, tree, node, node_path, production_var, production_class):
        method = getattr(production_class, "easy_cast_and_build", None)
        if method is None:
            return []
        parameters = [name for name in inspect.signature(method).parameters if name != "self"]
        role_parameters = production_role_parameters(production_class)
        keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
        references = []
        for index, parameter in enumerate(parameters):
            role = role_parameters.get(parameter)
            if role is None:
                continue
            if parameter in keywords:
                argument, positional_index = keywords[parameter], None
            elif index < len(node.args):
                argument, positional_index = node.args[index], index
            else:
                argument, positional_index = None, None
            references.append(
                self._role_reference(tree, node, node_path, production_var, role, parameter, argument, positional_index)
            )
        return references

    def _role_reference(self, tree, node, node_path, production_var, role, parameter, argument, positional_index):
        performer_class, uses_default = self._resolve_performer(tree, argument)
        return RoleArgumentReference(
            production_var=production_var,
            role=role,
            parameter=parameter,
            performer_expr=None if argument is None else ast.unparse(argument),
            positional_index=positional_index,
            performer_class=performer_class,
            uses_default=uses_default,
            node=node,
            node_path=node_path,
            statement_path=self._enclosing_statement_path(tree, node_path),
        )

    def _resolve_performer(
        self, tree: ast.AST, expression: Optional[ast.expr], depth: int = 0
    ) -> Tuple[Optional[str], bool]:
        """
        **Description**

        Reads, without running the script, what a performer argument builds.
        Returns ``(class name, uses default)``:

        - no argument, or ``None``: ``(None, True)``, the production's default;
        - ``Cls(...)``: ``("Cls", False)``, when the name starts with a capital, as
          class names do;
        - ``f(...)`` for a function defined in the script: what its ``return``
          statements build, when they all agree (all ``None``, or all the same
          class);
        - a variable: what its assignment builds;
        - anything else, such as an imported factory: ``(None, False)``, unknown.
          A function's name is never reported as a class.
        """
        if depth > 8:  # a chain of assignments or calls this long: give up
            return None, False
        if expression is None or (
            isinstance(expression, ast.Constant) and expression.value is None
        ):
            return None, True
        if isinstance(expression, ast.Name):
            assignment, _ = self._find_variable_instantiation(tree, expression.id)
            if assignment is None:
                return None, False
            return self._resolve_performer(tree, assignment.value, depth + 1)
        if not isinstance(expression, ast.Call):
            return None, False
        func = expression.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name is None:
            return None, False
        if isinstance(func, ast.Name):
            definition = self._find_function_definition(tree, name)
            if definition is not None:
                return self._resolve_returns(tree, definition, depth)
        return (name, False) if name[:1].isupper() else (None, False)

    def _find_function_definition(self, tree: ast.AST, name: str) -> Optional[ast.FunctionDef]:
        """The script's top-level ``def name(...)``, if any."""
        for statement in getattr(tree, "body", []):
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) and statement.name == name:
                return statement
        return None

    def _resolve_returns(self, tree, definition, depth) -> Tuple[Optional[str], bool]:
        """What a function returns, when all of its ``return`` statements agree."""
        returns, pending = [], list(definition.body)
        while pending:  # its own returns, not those of functions defined inside it
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            if isinstance(node, ast.Return):
                returns.append(node)
            pending.extend(ast.iter_child_nodes(node))
        if not returns:  # falls off the end: returns None
            return None, True
        results = {self._resolve_performer(tree, node.value, depth + 1) for node in returns}
        if len(results) == 1:
            return results.pop()
        return None, False

    def _enclosing_statement_path(self, tree: ast.AST, node_path: NodePath) -> NodePath:
        """The path of the innermost statement (in a statement list) containing a node."""
        for length in range(len(node_path), 0, -1):
            prefix = node_path[:length]
            if prefix[-1][1] is not None and isinstance(self._node_at_path(tree, prefix), ast.stmt):
                return prefix
        raise ValueError("The call is not inside a statement.")

    def replace_role_argument_in_ast(
        self,
        tree: ast.AST,
        role_ref: RoleArgumentReference,
        new_cast_option: CastMemberOption,
    ) -> ast.AST:
        """
        Casts ``new_cast_option`` for the role: its instantiation code goes right
        before the statement with the call, and the call gets its variable.
        """
        out = deepcopy(tree)
        call_node = self._node_at_path(out, role_ref.node_path)
        if not isinstance(call_node, ast.Call):
            raise ValueError("The role's call path no longer resolves to an ast.Call.")
        performer = ast.parse(new_cast_option.cast_member_expression(), mode="eval").body

        if role_ref.parameter == "fill_role":
            call_node.args[1] = performer
        elif role_ref.positional_index is not None:
            call_node.args[role_ref.positional_index] = performer
        else:
            call_node.keywords = [k for k in call_node.keywords if k.arg != role_ref.parameter]
            call_node.keywords.append(ast.keyword(arg=role_ref.parameter, value=performer))

        statement = self._node_at_path(out, role_ref.statement_path)
        self._replace_statement_at_path(
            out,
            role_ref.statement_path,
            self._parse_code_to_ast(new_cast_option.instantiation_code) + [statement],
        )
        self._add_imports_from_option(out, new_cast_option)
        return ast.fix_missing_locations(out)

    def find_cast_targets(self, tree: ast.AST) -> List[CastTarget]:
        """
        Every cast member a cast can swap, in a fixed order: the planning algorithms
        found by ``find_easy_cast_and_build_calls``, then the performers found by
        ``find_role_arguments``. A cast case refers to one by its index here.

        The first argument of a build call can look like both (``holder.planner`` for a
        production's planner role). It is then only a role argument, so it is listed once.
        """
        role_arguments = self.find_role_arguments(tree)
        role_calls = {id(ref.node) for ref in role_arguments if ref.positional_index == 0}
        algorithms = [
            call for call in self.find_easy_cast_and_build_calls(tree)
            if id(call.node) not in role_calls
        ]
        return [*algorithms, *role_arguments]

    def replace_cast_target_in_ast(
        self, tree: ast.AST, target: CastTarget, new_cast_option: CastMemberOption
    ) -> ast.AST:
        """
        Swaps one cast target (from ``find_cast_targets``) for ``new_cast_option``, and marks
        completion after the unique production build call, if all role fills are in the same
        sequential block before it.
        """
        # Marked first, on the original tree, so the target's paths still resolve.
        marked = self.mark_cast_built(tree, target)
        if isinstance(target, RoleArgumentReference):
            return self.replace_role_argument_in_ast(marked, target, new_cast_option)
        return self.replace_cast_member_in_ast(marked, target, new_cast_option)

    def mark_cast_built(self, tree: ast.AST, target: CastTarget) -> ast.AST:
        """Mark completion after a uniquely identified production build, when its order is clear."""
        out = deepcopy(tree)
        statement_path = self._cast_completion_statement_path(tree, target)
        if statement_path is None:
            return ast.fix_missing_locations(out)
        statement = self._node_at_path(out, statement_path)
        marker = ast.parse(f"globals()[{CAST_BUILT_FLAG!r}] = True").body
        self._replace_statement_at_path(out, statement_path, [statement, *marker])
        return ast.fix_missing_locations(out)

    def _cast_completion_statement_path(
        self, tree: ast.AST, target: CastTarget
    ) -> Optional[NodePath]:
        """Find a build call that follows every role fill in the same sequential block."""
        builds = []
        fills = []
        for node, node_path in self._iter_nodes_with_paths(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == target.production_var
            ):
                continue
            if node.func.attr == "easy_cast_and_build":
                builds.append(self._enclosing_statement_path(tree, node_path))
            elif node.func.attr == "fill_role":
                fills.append(self._enclosing_statement_path(tree, node_path))

        if len(builds) != 1:
            return None

        build_path = builds[0]
        build_index = build_path[-1][1]
        if build_index is None:
            return None
        for fill_path in fills:
            fill_index = fill_path[-1][1]
            if fill_path[:-1] != build_path[:-1] or fill_index is None or fill_index >= build_index:
                return None
        return build_path

    def _parse_code_to_ast(self, code_snippet: str) -> List[ast.stmt]:
        """Parse an instantiation snippet into one or more statements."""
        statements = ast.parse(code_snippet).body
        if not statements:
            raise ValueError("The replacement instantiation code must not be empty.")
        return statements

    def _replace_statement_at_path(
        self,
        tree: ast.AST,
        statement_path: NodePath,
        replacement_statements: List[ast.stmt],
    ) -> None:
        """Replace the statement at ``statement_path`` with ``replacement_statements``."""
        if not statement_path:
            raise ValueError("The instantiation path must identify a statement in a list field.")

        field_name, statement_index = statement_path[-1]
        if statement_index is None:
            raise ValueError("The instantiation path must end at an indexed list field.")

        parent = self._node_at_path(tree, statement_path[:-1])
        statements = getattr(parent, field_name)
        if not isinstance(statements, list):
            raise ValueError("The instantiation path does not identify a statement list.")
        statements[statement_index:statement_index + 1] = replacement_statements

    def _add_imports_from_option(self, tree: ast.AST, option: CastMemberOption) -> None:
        """Add option imports after the module docstring and existing imports."""
        if not isinstance(tree, ast.Module):
            raise ValueError("Cast-member replacement requires an ast.Module tree.")

        imports = []
        for import_statement in option.import_statements:
            parsed_nodes = ast.parse(import_statement).body
            if len(parsed_nodes) != 1 or not isinstance(parsed_nodes[0], (ast.Import, ast.ImportFrom)):
                raise ValueError("Each option import must contain exactly one import statement.")
            imports.append(parsed_nodes[0])

        existing_imports = {
            ast.dump(node, include_attributes=False)
            for node in tree.body
            if isinstance(node, (ast.Import, ast.ImportFrom))
        }
        imports = [
            node
            for node in imports
            if ast.dump(node, include_attributes=False) not in existing_imports
        ]
        if not imports:
            return

        insert_index = 1 if ast.get_docstring(tree, clean=False) is not None else 0
        while insert_index < len(tree.body) and isinstance(tree.body[insert_index], (ast.Import, ast.ImportFrom)):
            insert_index += 1
        tree.body[insert_index:insert_index] = imports

    def _remove_unused_import(self, tree: ast.AST, imported_name: str) -> None:
        """Remove an import alias only when its bound name is no longer used."""
        used_names = {
            node.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
        }
        if imported_name in used_names:
            return

        for node in tree.body[:]:
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            retained_aliases = [
                alias
                for alias in node.names
                if (alias.asname or alias.name.split(".")[-1]) != imported_name
            ]
            if len(retained_aliases) == len(node.names):
                continue
            if retained_aliases:
                node.names = retained_aliases
            else:
                tree.body.remove(node)

    def generate_cast_member_variants(
        self,
        target_file: Path,
        cast_member_alternatives: Optional[Dict[str, List[CastMemberOption]]] = None,
    ) -> List[Path]:
        """Generate one recast source file per registered alternative."""
        parsed_tree = ast.parse(target_file.read_text())
        cast_calls = self.find_easy_cast_and_build_calls(parsed_tree)
        if not cast_calls:
            return []
        if len(cast_calls) != 1:
            raise ValueError("Variant generation currently requires exactly one supported cast call.")

        cast_call = cast_calls[0]
        if cast_call.cast_member_type is None:
            raise ValueError("The detected cast member does not have a registered algorithm type.")

        alternatives = (
            get_alternatives_for_type(cast_call.cast_member_type)
            if cast_member_alternatives is None
            else cast_member_alternatives.get(cast_call.cast_member_type, [])
        )
        if not alternatives:
            raise ValueError(
                f"No cast-member alternatives registered for {cast_call.cast_member_type!r}."
            )

        self.output_dir.mkdir(parents=True, exist_ok=True)
        output_files = []
        for option in alternatives:
            output_tree = self.replace_cast_member_in_ast(parsed_tree, cast_call, option)
            output_file = self.output_dir / f"{target_file.stem}_{option.name}.py"
            output_file.write_text(ast.unparse(output_tree) + "\n")
            output_files.append(output_file)

        return output_files

    def find_all_imported_production_class_names(self, tree: ast.AST) -> List[str]:
        """
        **Description**

        Walk through the AST to find all class names that are imported from:
        - brom_drake.productions.all, or
        - any submodule of brom_drake.productions

        **Arguments**

        tree: ast.AST
            The abstract syntax tree of the target Python file.

        **Returns**

        imported_class_names: List[str]
            A list of class names that are imported from brom_drake.productions.all.
        """
        # Setup a list to store the names of imported classes from brom_drake.productions.all
        imported_class_names: List[str] = []

        # Walk through the AST to find all import statements
        for node in ast.walk(tree):
            # Check for both "import brom_drake.productions.all" and "from brom_drake.productions.all import ClassName"
            if isinstance(node, ast.ImportFrom) and node.module == "brom_drake.productions.all":
                for alias in node.names:
                    imported_class_names.append(alias.asname or alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "brom_drake.productions.all":
                        # If the entire module is imported, we can't determine which classes are used without further analysis.
                        # For simplicity, we will assume that all classes from brom_drake.productions.all could be used.
                        # In a more advanced implementation, we could analyze attribute accesses to determine which classes are actually used.
                        return []  # Returning an empty list to indicate that all classes could be used.
            
            # Additionally, we should also check for imports from submodules of brom_drake.productions
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("brom_drake.productions"):
                for alias in node.names:
                    imported_class_names.append(alias.asname or alias.name)

            # brom_drake.all re-exports every production alongside everything else (planners, grippers),
            # so only the names that are production classes count. brom_drake's starters import this way.
            elif isinstance(node, ast.ImportFrom) and node.module == "brom_drake.all":
                for alias in node.names:
                    if _is_production_class_name(alias.name):
                        imported_class_names.append(alias.asname or alias.name)

        return imported_class_names

    def find_production_instances(self, tree: ast.AST) -> List[ProductionReference]:
        """
        **Description**
        
        Walk through the AST to find all variable assignments that instantiate a Production class.
        A Production class is any class that is:
        1. Imported from brom_drake.productions.all (either directly or via an alias).
        2. A subclass of BaseProduction.

        **Arguments**
        
        tree: ast.AST
            The abstract syntax tree of the target Python file.

        **Returns**

        production_instances: List[ProductionReference]
            A list of ProductionReference objects containing information about each production instance found.
        """
        # Walk through the AST to find all variable assignments
        prod_aliases: Dict[str, object] = {}
        prod_names: Dict[str, type] = {}

        # Collect how brom_drake.productions.all is imported.
        all_imported_production_names = self.find_all_imported_production_class_names(tree)
        assert len(all_imported_production_names) > 0, "No classes from brom_drake.productions.all are imported in the target file. Cannot find production instances without any imports from brom_drake.productions.all."

        production_instances: List[ProductionReference] = []
        for node, node_path in self._iter_nodes_with_paths(tree):
            # Find all variable assignments that instantiate one of the imported *Production* classes
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                func = node.value.func
                class_type: type|None = None

                # Check if the instantiation is of the form "ClassName()" where ClassName is directly imported from brom_drake.productions.all
                if isinstance(func, ast.Name) and func.id in all_imported_production_names:
                    class_type = getattr(brom_all, func.id, None)

                # Check if the instantiation is of the form "alias.ClassName()" where alias is an alias for brom_drake.productions.all
                elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                    if func.value.id in all_imported_production_names:
                        class_type = getattr(brom_all, func.value.id, None)

                # If we have identified a class type and it is a subclass of BaseProduction, we consider it a production instance
                if class_type and issubclass(class_type, brom_all.BaseProduction) and node.targets and isinstance(node.targets[0], ast.Name):
                    production_instances.append(
                        ProductionReference(
                            variable_name=node.targets[0].id,
                            production_class=class_type,
                            node=node,
                            node_path=node_path,
                        )
                    )

        return production_instances

    def generate_restaged_code(self, target_file: Path) -> List[Path]:
        # Setup

        # Read contents of the target file and put it into a syntax tree
        target_file_contents = target_file.read_text()
        parsed_tree = ast.parse(target_file_contents)

        # Find the Production instantiations in the syntax tree
        production_instantiations = self.find_production_instances(parsed_tree)
        assert len(production_instantiations) == 1, f"Expected exactly one production instantiation in the target file, but found {len(production_instantiations)}. Found instantiations: {[instance.production_class.__name__ for instance in production_instantiations]}"

        # Replace the Production instantiations with new ones based on the RELATED_PRODUCTIONS mapping
        alternative_productions: List[type] = find_all_alternative_productions(production_instantiations[0].production_class)
        
        # Create a new syntax tree for each alternative production and write it to a new file
        new_files: List[Path] = []
        for detected_prod in production_instantiations:
            print(f"Detected production instantiation: {detected_prod.variable_name} = {detected_prod.production_class.__name__}()")
            
            print(f"Alternative productions to consider for restaging: {[prod.__name__ for prod in alternative_productions]}")
            for alt_prod in alternative_productions:
                new_tree = self.replace_production_in_ast(parsed_tree, production_instantiations[0], alt_prod)
                new_tree = force_watcher_in_ast(new_tree, alt_prod)
                new_file_path = self.output_dir / f"{target_file.stem}_{alt_prod.__name__}.py"

                # Write the new syntax tree to a new file
                # - Make sure to create the output directory if it does not exist
                self.output_dir.mkdir(parents=True, exist_ok=True)

                # - Write file and save the written files to a list to return
                new_file_path.write_text(ast.unparse(new_tree))
                new_files.append(new_file_path)

        return new_files

    def replace_production_in_ast(self, tree: ast.AST, ref: ProductionReference, new_production: type) -> ast.AST:
        """
        **Description**

        Searches through the tree AST to find the node corresponding to the production reference and replaces it with a new production.

        **Arguments**

        tree: ast.AST
            The abstract syntax tree of the target Python file.

        ref: ProductionReference
            A reference to the production instance that we want to replace.

        new_production: type
            The new production class that we want to use to replace the original production.
        """
        # Copy the original tree to avoid modifying it in place
        out = deepcopy(tree)
        self.swap_notes = []

        # First, import the new production next to the original one. The script may still use the
        # original's name elsewhere, so that stays.
        if new_production is not ref.production_class:
            _import_production_in_ast(out, ref.production_class.__name__, new_production.__name__)

        # Second, find and replace using the captured path from the original tree.
        node = self._node_at_path(out, ref.node_path)
        print(f"Found node corresponding to production reference at path {ref.node_path}: {ast.dump(node)}")

        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            func = node.value.func

            # Check if the instantiation is of the form "ClassName()"
            if isinstance(func, ast.Name) and func.id == ref.production_class.__name__:
                func.id = new_production.__name__

            # Check if the instantiation is of the form "alias.ClassName()"
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.attr == ref.production_class.__name__:
                    func.attr = new_production.__name__

            # Replace the original production class with the new production class in the node
            node.value.func = ast.Name(id=new_production.__name__, ctx=ast.Load())

            self.swap_notes = fit_constructor_call(
                node.value, ref.production_class, new_production, constants(tree)
            )

        return ast.fix_missing_locations(out)

    def apply_scenario_in_ast(
        self,
        tree: ast.AST,
        ref: ProductionReference,
        production_class: type,
        values: Dict[str, Any],
    ) -> ast.AST:
        """
        **Description**

        Passes scenario values to the production's constructor. The call becomes, for example::

            production = ShelfPlanning1(
                meshcat_port_number=port,
                **ShelfPlanning1.Scenario.constructor_kwargs({'shelf_pose': {...}}),
            )

        so Brom converts the values (poses become RigidTransforms) when the restaged file runs.
        Arguments the file already passed for the same parameters are removed, and so are
        arguments that a set value's ``mutually_exclusive`` group rules out (setting
        ``start_pose`` removes ``start_configuration``).

        **Arguments**

        tree: ast.AST
            The abstract syntax tree, after :meth:`replace_production_in_ast`.

        ref: ProductionReference
            The production instance to change.

        production_class: type
            The production class the call constructs; its ``Scenario`` must declare the values.

        values: dict
            Scenario values already checked by ``production_class.Scenario.validate``. They are
            written as literals, never parsed as code.
        """
        out = deepcopy(tree)
        node = self._node_at_path(out, ref.node_path)
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)):
            raise ValueError("The production instance is not assigned from a constructor call.")
        call = node.value

        replaced = set(values)
        # The script may pass a setting by the name it had in an older brom_drake
        replaced.update(
            old for old, new in renamed_settings(production_class).items() if new in values
        )
        for group in production_class.Scenario.mutually_exclusive:
            if any(values.get(name) is not None for name in group):
                replaced.update(group)

        # Two ways to choose where the arm starts, of which a production takes one
        for name, other in (START_SETTINGS, START_SETTINGS[::-1]):
            if values.get(name):
                replaced.add(other)

        self._move_positional_arguments_to_keywords(call, production_class, replaced)
        call.keywords = [keyword for keyword in call.keywords if keyword.arg not in replaced]
        for keyword in call.keywords:
            if keyword.arg is None and isinstance(keyword.value, ast.Dict):
                entries = [
                    (key, value)
                    for key, value in zip(keyword.value.keys, keyword.value.values)
                    if not (isinstance(key, ast.Constant) and key.value in replaced)
                ]
                keyword.value.keys = [key for key, _ in entries]
                keyword.value.values = [value for _, value in entries]
        call.keywords.append(
            ast.keyword(
                arg=None,
                value=ast.Call(
                    func=ast.Attribute(
                        value=ast.Attribute(
                            value=deepcopy(call.func), attr="Scenario", ctx=ast.Load()
                        ),
                        attr="constructor_kwargs",
                        ctx=ast.Load(),
                    ),
                    args=[_json_literal(values)],
                    keywords=[],
                ),
            )
        )
        return ast.fix_missing_locations(out)

    def _move_positional_arguments_to_keywords(
        self, call: ast.Call, production_class: type, names: set
    ) -> None:
        """Turn the call's positional arguments into keywords when one of them sets a name in
        ``names``, so it can be removed without shifting the others."""
        if not call.args:
            return
        if any(isinstance(argument, ast.Starred) for argument in call.args):
            raise ValueError(
                "Cannot apply scenario values to a production constructed with *args; "
                "pass its arguments by keyword."
            )
        parameters = [
            parameter
            for parameter in inspect.signature(production_class).parameters.values()
            if parameter.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if len(call.args) > len(parameters):
            raise ValueError(
                f"{production_class.__name__} is given more positional arguments than it names."
            )
        bound = parameters[: len(call.args)]
        if not any(parameter.name in names for parameter in bound):
            return
        if any(parameter.kind is inspect.Parameter.POSITIONAL_ONLY for parameter in bound):
            raise ValueError(
                f"Cannot replace positional-only arguments of {production_class.__name__}."
            )
        call.keywords = [
            ast.keyword(arg=parameter.name, value=argument)
            for parameter, argument in zip(bound, call.args)
        ] + call.keywords
        call.args = []

    def restage_and_run(self, target_file: Path) -> None:
        """
        **Description**

        A convenience method that combines the generation of restaged code with running the generated code.

        **Arguments**

        target_file: Path
            The path to the target Python file to restage and run.
        """
        # 
        new_files = self.generate_restaged_code(target_file)
        processes: Dict[Path, subprocess.Popen] = {}

        for file in new_files:
            print(f"Starting restaged file in parallel process: {file}")
            processes[file] = subprocess.Popen([sys.executable, str(file)])

        failed_files: List[Tuple[Path, int]] = []
        for file, process in processes.items():
            return_code = process.wait()
            print(f"Finished restaged file: {file} (exit code: {return_code})")
            if return_code != 0:
                failed_files.append((file, return_code))

        if failed_files:
            failed_summary = ", ".join([f"{path} (code {code})" for path, code in failed_files])
            raise RuntimeError(f"One or more restaged files failed: {failed_summary}")