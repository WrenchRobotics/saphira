import ast
from dataclasses import dataclass
from typing import List, Optional, Tuple

NodePath = List[Tuple[str, Optional[int]]]


@dataclass
class RoleArgumentReference:
    """
    Reference to the performer a script gives for one role: an argument of an
    ``easy_cast_and_build()`` call (such as ``tracker=...``), or the performer of a
    ``fill_role(kRole, performer)`` call.
    """

    #: The production variable the call is made on (e.g., ``"production"``)
    production_var: str
    #: The role's name (e.g., ``"JointTrajectoryTracker"``)
    role: str
    #: The ``easy_cast_and_build`` parameter (e.g., ``"tracker"``), or ``"fill_role"``
    parameter: str
    #: Source of the performer expression, or None when the argument is not given
    performer_expr: Optional[str]
    #: Index among the call's positional arguments, if passed positionally
    positional_index: Optional[int]
    #: The class the performer is made from, when it can be read from the script
    #: (never a function's name: a call to a factory that cannot be followed is None)
    performer_class: Optional[str]
    #: True when the production's default performer plays the role: the argument is
    #: missing or ``None``, or is a call to a script function that returns ``None``
    uses_default: bool
    node: ast.Call
    node_path: NodePath
    #: Path of the statement that contains the call (new code goes before it)
    statement_path: NodePath
