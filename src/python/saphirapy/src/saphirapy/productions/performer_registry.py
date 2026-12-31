"""
The curated performers Saphira can cast for a role, looked up by role name.

brom_drake's roles (``kJointTrajectoryTracker``, ``kOnlineMotionPlanner``, ...) say
which ports a performer must have, and packages declare their performers under
``brom_drake.performers.<role name>`` entry points, each with a factory
``create_performer(plant, arm_model, **config)``. Saphira does not run whatever an
environment happens to declare: it only casts the performers listed here, each
pinned to an exact package version and its PyPI hashes. The Wrench API sends a
performer's name, never a package or a URL, and a name not in this list is refused.

To add a performer, add an entry with the package's exact version and the sha256 of
every file PyPI serves for that version (wheel and sdist), from
``https://pypi.org/pypi/<package>/<version>/json``. Lock whatever else it needs, its
dependencies' dependencies included, in ``dependencies``, the same way. Leave out what
Saphira's own dependencies already bring (brom_drake, Drake, numpy, ...): the performer
uses Saphira's, and an entry that would replace one of Saphira's pins is refused. Each
locked package needs a wheel. docs/security.md says how to update a lock.
"""

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

from ..syntax_tree.cast_member_option import CastMemberOption

#: The ``easy_cast_and_build`` parameters that take a performer, and their roles, for
#: brom_drake older than 1.3.3. Newer productions declare ``role_parameters`` themselves;
#: see ``restaging.production_role_parameters``.
ROLE_PARAMETERS: Dict[str, str] = {
    "tracker": "JointTrajectoryTracker",
    "planner": "OnlineMotionPlanner",
}

#: The role constants a script may pass to ``fill_role``, and their role names.
ROLE_CONSTANTS: Dict[str, str] = {
    "kJointTrajectoryTracker": "JointTrajectoryTracker",
    "kOnlineMotionPlanner": "OnlineMotionPlanner",
}

#: The performer a production casts for a role when the script gives none.
DEFAULT_PERFORMERS: Dict[str, str] = {"JointTrajectoryTracker": "inverse_dynamics"}

LOADER_IMPORT = "from brom_drake.productions.roles.performers import load_performer_factory"


@dataclass(frozen=True)
class LockedPackage:
    """A package at an exact version, with the sha256 of every file PyPI serves for it."""

    name: str
    version: str
    sha256: Tuple[str, ...]

    @property
    def requirement(self) -> str:
        return f"{self.name}=={self.version}"

    def requirement_line(self) -> str:
        """A pip requirements line with hashes, for ``pip install --require-hashes``."""
        hashes = " ".join(f"--hash=sha256:{digest}" for digest in self.sha256)
        return f"{self.requirement} {hashes}"


@dataclass(frozen=True)
class CuratedPerformer:
    """
    One performer Saphira may cast.

    *Attributes*

    name: str
        The performer's entry point name (e.g., ``"armour"``), which is also how the
        Wrench API refers to it.
    role: str
        The role it fills (e.g., ``"JointTrajectoryTracker"``).
    package: str
        The distribution that declares it.
    version: str, optional
        The exact version to install. None for brom_drake's own performers, which
        come with the brom_drake that Saphira pins.
    sha256: tuple of str
        The hashes of every file PyPI serves for that version.
    dependencies: tuple of LockedPackage
        Everything else the package needs that Saphira's own dependencies do not bring.
    class_names: tuple of str
        Classes the performer is an instance of, to recognise it in a script.
    description: str
        One line for reports.
    max_time_steps: dict
        The largest plant time step (s) this performer keeps its guarantees at, by production
        name, as the performer's package states it. Saphira runs the performer's cases at no more
        than this, whatever the production suggests (see ``simulation_settings``); brom_drake knows
        only its own performers, so this lives here, with the pinned version it was checked for.
    extra_arguments: tuple of str
        More keyword arguments for the performer's factory, as code. ``{production}`` stands for
        the script's production variable, so an argument can read what the production describes
        (for example, ``"obstacles=[({production}.obstacle_center, {production}.obstacle_size)]
        if hasattr({production}, 'obstacle_center') else []"``). Keep them production-agnostic:
        cast targets do not say which production class a script uses.
    productions: tuple of str, optional
        The productions it is offered in, by name; None for every production with its role. A
        performer that cannot be built in a production must leave it out here, because a cast
        that fails before it is built fails the user's run.
    excluded_productions: tuple of str
        The productions it is not offered in, by name, when it runs in all others.
    refusals: tuple of str
        Texts in the errors with which it refuses settings it cannot work with, such as a time
        step the script sets. A cast that ends in one before it is built says something about the
        performer, not about Saphira's casting, so it is a failed cast and not a cast error.
    variable: str, optional
        The variable the script's performer is stored in. Defaults to ``saphira_<name>``; give
        performers of different roles that share a name different variables, so both can be
        cast in one script.
    """

    name: str
    role: str
    package: str
    version: Optional[str] = None
    sha256: Tuple[str, ...] = field(default_factory=tuple)
    dependencies: Tuple[LockedPackage, ...] = field(default_factory=tuple)
    class_names: Tuple[str, ...] = field(default_factory=tuple)
    description: str = ""
    max_time_steps: Mapping[str, float] = field(default_factory=dict)
    extra_arguments: Tuple[str, ...] = field(default_factory=tuple)
    productions: Optional[Tuple[str, ...]] = None
    excluded_productions: Tuple[str, ...] = field(default_factory=tuple)
    refusals: Tuple[str, ...] = field(default_factory=tuple)
    variable: Optional[str] = None

    @property
    def needs_install(self) -> bool:
        return self.version is not None

    @property
    def requirement(self) -> Optional[str]:
        """``package==version``, or None when it ships with brom_drake."""
        return f"{self.package}=={self.version}" if self.needs_install else None

    @property
    def lock(self) -> Tuple[LockedPackage, ...]:
        """All that is installed for this performer. Empty when it ships with brom_drake."""
        if not self.needs_install:
            return ()
        return (LockedPackage(self.package, self.version, self.sha256), *self.dependencies)

    def runs_in(self, production_name: Optional[str]) -> bool:
        """
        Whether it is offered in a production. A production that is not known (None) gets only
        the performers that ``productions`` does not limit.
        """
        if production_name in self.excluded_productions:
            return False
        return self.productions is None or production_name in self.productions

    def variable_name(self) -> str:
        return self.variable or f"saphira_{self.name}"

    def to_option(self, production_var: str) -> CastMemberOption:
        """
        The code that casts this performer in a script whose production is
        ``production_var``. It builds the performer from the station's controller
        plant (the arm's nominal model), after the production's scene is ready, with any
        ``extra_arguments``.
        """
        variable = self.variable_name()
        extra = "".join(
            f"    {argument.replace('{production}', production_var)},\n"
            for argument in self.extra_arguments
        )
        code = (
            f"getattr({production_var}, 'prepare_scene', lambda: None)()\n"
            f"{variable} = load_performer_factory({self.role!r}, {self.name!r})(\n"
            f"    {production_var}.station.controller_plant,\n"
            f"    {production_var}.station.controller_arm,\n"
            f"{extra}"
            ")"
        )
        return CastMemberOption(
            name=self.name,
            import_statements=[LOADER_IMPORT],
            instantiation_code=code,
            variable_name=variable,
            method_to_call="",
            role=self.role,
            package_requirement=self.requirement,
        )


#: How brom_drake's JointServo refuses gains too strong for the time step and the arm
UNSTABLE_SERVO = "The servo's gains would make the simulation unstable"

CURATED_PERFORMERS: Tuple[CuratedPerformer, ...] = (
    CuratedPerformer(
        name="inverse_dynamics",
        role="JointTrajectoryTracker",
        package="brom_drake",
        class_names=("InverseDynamicsTracker",),
        description="brom_drake's default tracker: inverse dynamics with PD feedback.",
    ),
    # These two send joint positions to a simulated servo. They have no class_names on purpose: a
    # script that casts a PositionCommandTracker with its own command shaper should still be
    # compared with the servo alone.
    #
    # They are offered only in CornerTracking1, the production made for them. In
    # CircleCalibration1 the servo refuses the default arm, the WidowX AI, whose model has no
    # motor inertia (it accepts the UFACTORY 850, but this list goes by production, not by arm).
    # In CornellTech2 the shaper never gets the whole trajectory it needs before the run; the
    # servo alone runs there, and is left out only to not add a case to every run.
    CuratedPerformer(
        name="position_command",
        role="JointTrajectoryTracker",
        package="brom_drake",
        description="Sends the desired joint positions to a simulated joint servo.",
        productions=("CornerTracking1",),
        refusals=(UNSTABLE_SERVO,),
    ),
    CuratedPerformer(
        name="shaped_position_command",
        role="JointTrajectoryTracker",
        package="brom_drake",
        description=(
            "Sends a simulated joint servo positions that make up for its lag and friction, "
            "from a model of the arm."
        ),
        productions=("CornerTracking1",),
        refusals=(UNSTABLE_SERVO,),
    ),
    CuratedPerformer(
        name="armour",
        role="JointTrajectoryTracker",
        package="brom-robust-tracking-ideas",
        version="0.1.0",
        sha256=(
            "62b0ac9eb713ca6149a3b1a8935f67f46417fe1871c5024574d52d21391aad0c",
            "6e6f690d080eed22934ff7dc47ec5af9e4c4b33ef306bc21d1336aaa52cb03ec",
        ),
        class_names=("RobustTrackingArmController",),
        description="ARMOUR's robust tracking controller, with tracking error bounds.",
        # With every link 3% heavier than modelled, ARMOUR keeps V below V_M at 0.25 ms on the
        # Kinova Gen3, but not at 0.5 ms (1.27 times V_M) or 1 ms (3.2 times); on the WidowX AI it
        # holds up to 1 ms (the Phase 4 time-step sweep, brom-robust-tracking-ideas 0.1.0).
        max_time_steps={"CornellTech2": 2.5e-4, "CircleCalibration1": 1e-3},
        # Not in CornerTracking1: the UFACTORY 850's joints have friction there (since Drake 1.60),
        # which ARMOUR's model lacks. Its torques never overcome it, so the arm stands still, up to
        # 24 cm from the path, and yet scores well on overshoot and final error. The same happens
        # in CircleCalibration1 on that arm, but this list goes by production, not by arm.
        excluded_productions=("CornerTracking1",),
    ),
)


def cast_refusal(names_and_roles: Iterable[Tuple[str, str]], error: str) -> bool:
    """Whether ``error`` is one of these curated performers refusing the settings it got."""
    return any(
        refusal in error
        for performer in CURATED_PERFORMERS
        if (performer.name, performer.role) in set(names_and_roles)
        for refusal in performer.refusals
    )


def performers_for_role(
    role: str, production_name: Optional[str] = None
) -> List[CuratedPerformer]:
    """
    The curated performers for ``role`` (a role name) that run in ``production_name``, in the
    list's order. See ``CuratedPerformer.runs_in``.
    """
    return [
        performer
        for performer in CURATED_PERFORMERS
        if performer.role == role and performer.runs_in(production_name)
    ]


def get_curated_performer(name: str, role: Optional[str] = None) -> CuratedPerformer:
    """
    The curated performer called ``name`` (for ``role``, if given).

    :raises KeyError: If no curated performer has that name and role.
    """
    for performer in CURATED_PERFORMERS:
        if performer.name == name and (role is None or performer.role == role):
            return performer
    raise KeyError(f"No curated performer named {name!r}" + (f" for {role}" if role else ""))


def curated_performer_for_class(
    role: str, class_name: Optional[str], uses_default: bool = False
) -> Optional[CuratedPerformer]:
    """
    The curated performer a script casts for ``role``: the production's default
    when ``uses_default`` (the script gives no performer, or one that is ``None``),
    otherwise the one whose class is ``class_name``. None if it is not curated.
    """
    if uses_default:
        default = DEFAULT_PERFORMERS.get(role)
        return None if default is None else get_curated_performer(default, role)
    if class_name is None:
        return None
    for performer in CURATED_PERFORMERS:
        if performer.role == role and class_name in performer.class_names:
            return performer
    return None
