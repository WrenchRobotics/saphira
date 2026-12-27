from dataclasses import dataclass
from typing import List, Optional


@dataclass
class CastMemberOption:
    """
    A registered alternative implementation for a cast member.

    ``variable_name`` is the variable the instantiation code defines. The cast member
    becomes ``variable_name.method_to_call`` (a planning function, for example), or
    the variable itself when ``method_to_call`` is empty (a performer filling a role).
    ``role`` and ``package_requirement`` are set for curated performers: the role
    they fill, and the pinned package they come from (None when it ships with
    brom_drake).
    """

    name: str
    import_statements: List[str]
    instantiation_code: str
    variable_name: str
    method_to_call: str = ""
    role: Optional[str] = None
    package_requirement: Optional[str] = None

    def cast_member_expression(self) -> str:
        """The expression that takes the cast member's place in the call."""
        if self.method_to_call:
            return f"{self.variable_name}.{self.method_to_call}"
        return self.variable_name
