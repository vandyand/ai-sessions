"""Typed harness capability contract, independent of registry and application code."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from re import Pattern
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Protocol, Sequence

if TYPE_CHECKING:
    from .deletion import DeletePlan

from .liveness import LivenessContext
from .model import (
    Availability,
    BudgetPolicy,
    Checkpoint,
    LivenessSession,
    NativeRef,
    NativeSession,
    NativeWrite,
    PreparedTarget,
    ReadSnapshot,
    Session,
    SourceKind,
    Turn,
)


class ReadHook(Protocol):
    def __call__(self, ref: NativeRef, *, latest_window: bool = True) -> ReadSnapshot: ...


class WriteHook(Protocol):
    def __call__(
        self,
        *,
        cwd: str,
        turns: list[Turn],
        prepared: PreparedTarget,
        title: str = "",
        created: float | None = None,
    ) -> NativeWrite: ...


class ResolveHook(Protocol):
    def __call__(self, session_id: str) -> NativeRef | None: ...


class DeletePlanHook(Protocol):
    def __call__(self, ref: NativeRef) -> DeletePlan: ...


class ExecuteDeleteHook(Protocol):
    def __call__(self, plan: DeletePlan) -> None: ...


class AvailabilityHook(Protocol):
    def __call__(self, ref: NativeRef) -> Availability: ...


class TranscriptFilesHook(Protocol):
    """A session's transcript files by their plain names, the main file last."""

    def __call__(self, ref: NativeRef) -> tuple[Path, ...]: ...


class CheckpointHook(Protocol):
    def __call__(self, ref: NativeRef) -> Checkpoint: ...


class ReadSinceHook(Protocol):
    """Read the turns strictly after ``checkpoint``, up to the current complete cursor.

    Returns None when the checkpoint cannot be located.
    """

    def __call__(self, ref: NativeRef, checkpoint: Checkpoint) -> ReadSnapshot | None: ...


class PastedContentsHook(Protocol):
    """Return the text of every paste the harness recorded for a session."""

    def __call__(self, ref: NativeRef) -> list[str]: ...


class InjectedPromptHook(Protocol):
    """Whether user-role text was injected by the harness rather than typed by the user."""

    def __call__(self, text: str) -> bool: ...


class ExtraDirArgsHook(Protocol):
    """Arguments that let a session read and write ``directory`` outside its workspace."""

    def __call__(self, directory: str) -> list[str]: ...


class SupervisorLaunchHook(Protocol):
    """Prepare scoped supervisor folder access; dry runs must have no side effects.

    Return the final argv, or raise BridgeError if access cannot be established.
    Keep preparation attachments in resources until the terminal exits.
    Providers without this hook use extra_dir_args instead.
    """

    def __call__(
        self,
        command: list[str],
        *,
        session_id: str,
        cwd: str,
        directory: str,
        dry_run: bool = False,
        resources: ExitStack,
    ) -> list[str]: ...


class ChangeStatusHook(Protocol):
    def __call__(self, ref: NativeRef, checkpoint: Checkpoint) -> str: ...


class PrepareTargetHook(Protocol):
    def __call__(
        self, command: tuple[str, ...], cwd: str, options: Mapping[str, Any]
    ) -> PreparedTarget: ...


class DiscoverHook(Protocol):
    def __call__(self, context: Any, *, use_cache: bool = True) -> Iterable[NativeSession]: ...


class RediscoverHook(Protocol):
    """Reread only the sessions ``refs`` name, giving what ``discover`` would for them."""

    def __call__(self, context: Any, refs: Sequence[NativeRef]) -> Iterable[NativeSession]: ...


class ResumeArgsHook(Protocol):
    def __call__(
        self,
        *,
        session_id: str,
        source: SourceKind,
        resume_id: str,
        parent_id: str,
        native: bool,
    ) -> list[str]: ...


class ResumeNameArgsHook(Protocol):
    """Arguments, after the resume arguments, that show a named session's name on resume."""

    def __call__(self, name: str) -> list[str]: ...


class NewSessionArgsHook(Protocol):
    """Arguments that start a brand-new session, after the launch prefix.

    ``session_id`` is the id the caller wants the session to have, or None when the
    harness assigns its own.  ``name`` is the title it should show from the start.
    A harness that cannot be given either ignores it.
    """

    def __call__(self, *, session_id: str | None, name: str = "") -> list[str]: ...


class CreateSessionHook(Protocol):
    """Store an empty session named ``name`` that the harness can then resume.

    For a harness that cannot name a session it starts, so the title is in
    place before its first prompt and the harness never generates its own.
    """

    def __call__(self, *, cwd: str, name: str) -> NativeRef: ...


class PublishNameHook(Protocol):
    def __call__(self, session: Any, name: str) -> str: ...


@dataclass(frozen=True, slots=True)
class StorageUpgrade:
    """What a storage upgrade did, and where each tracked checkpoint now lies.

    Rewriting stored history can move every checkpoint recorded against it.
    ``checkpoints`` maps each caller label to its translated checkpoint; a
    label that is absent was not translated and must not be trusted.
    """

    notices: tuple[str, ...] = ()
    checkpoints: Mapping[str, Checkpoint] = field(default_factory=dict)


class UpgradeStorageHook(Protocol):
    def __call__(
        self,
        *,
        session_id: str,
        storage: str,
        command: tuple[str, ...],
        report: Callable[[str], None],
        checkpoints: Mapping[str, Checkpoint],
    ) -> StorageUpgrade: ...


class ProtectCheckpointHook(Protocol):
    def __call__(self, ref: NativeRef, checkpoint: Checkpoint) -> Checkpoint | None: ...


class LivenessHook(Protocol):
    def __call__(
        self, context: LivenessContext, home: Path, sessions: Iterable[LivenessSession]
    ) -> Mapping[str, int]: ...


class TurnStateHook(Protocol):
    """Report what a running harness process is doing.

    Returns ``"working"`` mid-turn, ``"idle"`` between turns, ``"headless"``
    for a run no terminal drives (a script's batch job or a shared daemon),
    or ``""`` when it cannot tell.
    """

    def __call__(self, *, pid: int, home: Path, storage: str, command: tuple[str, ...]) -> str: ...


@dataclass(frozen=True, slots=True)
class Unsupported:
    reason: str


@dataclass(frozen=True, slots=True)
class MessagingHooks:
    """Optional native messaging; transport imports remain lazy."""

    send: Callable[[dict, str, str, dict], dict]
    receivers: Callable[[Path], list[dict]] | None = None
    prepare: Callable[[Path | None], dict] | None = None
    register: Callable[[dict, Mapping[str, str]], dict | None] | None = None
    forget: Callable[[dict], dict] | None = None
    hook_file: str = ""
    # Extra hook events that recheck registration, such as an idle notice: an
    # idle session gets no prompt or tool call to register from.
    idle_events: tuple[str, ...] = ()
    remote_arg: str = ""
    sender_environment: str = ""
    unavailable_reason: Callable[[str], str | None] | None = None


def launches_dangerous(adapter: "HarnessAdapter", arguments: Sequence[str]) -> bool:
    """Whether native launch arguments select the harness's dangerous mode."""
    return any(
        _contains_flags(arguments, flags)
        for flags in (adapter.dangerous_args, *adapter.dangerous_aliases)
    )


def _contains_flags(arguments: Sequence[str], flags: tuple[str, ...]) -> bool:
    """Whether ``flags`` appear in order, also as ``--option=value`` for a pair."""
    args = list(arguments[: arguments.index("--")] if "--" in arguments else arguments)
    if not flags:
        return False
    for index in range(len(args) - len(flags) + 1):
        if tuple(args[index : index + len(flags)]) == flags:
            return True
    if len(flags) == 2 and flags[0].startswith("--"):
        return f"{flags[0]}={flags[1]}" in args
    return False


@dataclass(frozen=True, slots=True)
class HarnessAdapter:
    name: str
    label: str
    short_label: str
    order: int
    home: Path
    default_command: tuple[str, ...]
    dangerous_args: tuple[str, ...]
    source_kinds: frozenset[SourceKind]
    id_patterns: tuple[Pattern[bytes], ...]
    read: ReadHook | Unsupported
    write: WriteHook | Unsupported
    resolve: ResolveHook | Unsupported
    availability: AvailabilityHook | Unsupported
    checkpoint: CheckpointHook | Unsupported
    change_status: ChangeStatusHook | Unsupported
    budget: BudgetPolicy
    # Older spellings of dangerous_args that still mean the dangerous launch mode.
    dangerous_aliases: tuple[tuple[str, ...], ...] = ()
    liveness_source_kinds: frozenset[SourceKind] = frozenset((SourceKind.INTERACTIVE,))
    liveness_executables: frozenset[str] = frozenset()
    scratch_patterns: tuple[Pattern[str], ...] = ()
    discover: DiscoverHook | Unsupported = Unsupported("discovery is not installed")
    rediscover: RediscoverHook | Unsupported = Unsupported("rereading one session is not supported")
    messaging: MessagingHooks | None = None
    resume_args: ResumeArgsHook | Unsupported = Unsupported("resume is not installed")
    resume_name_args: ResumeNameArgsHook | Unsupported = Unsupported(
        "the harness shows a resumed session's name without launch arguments"
    )
    # Launch arguments that switch off a question dialog which blocks the session.
    no_question_args: tuple[str, ...] = ()
    # Records "trusted" for folders in the harness's own trust file before a launch.
    trust_folders: object = None
    # Reads the session a transcript was forked from (an account copy keeps its handle).
    forked_from: object = None
    # Other model providers the harness can run on ({name: spec}), and the
    # environment that points one launch at a provider (see launch_backends).
    launch_backends: object = None
    backend_environment: object = None
    publish_name: PublishNameHook | Unsupported = Unsupported("rename is not supported")
    inspect_liveness: LivenessHook | Unsupported = Unsupported("liveness is not installed")
    prepare_target: PrepareTargetHook | Unsupported = Unsupported(
        "dynamic target preparation is not installed"
    )
    upgrade_storage: UpgradeStorageHook | Unsupported = Unsupported(
        "stored sessions need no upgrade before resuming"
    )
    protect_checkpoint: ProtectCheckpointHook | Unsupported = Unsupported(
        "checkpoint protection is not supported"
    )
    turn_state: TurnStateHook | Unsupported = Unsupported("turn state is not reported")
    read_since: ReadSinceHook | Unsupported = Unsupported("incremental reads are not supported")
    pasted_contents: PastedContentsHook | Unsupported = Unsupported(
        "pastes are not recorded apart from the prompt"
    )
    injected_prompt: InjectedPromptHook | Unsupported = Unsupported(
        "the harness injects no user-role context"
    )
    new_session_args: NewSessionArgsHook | Unsupported = Unsupported(
        "starting a new session with chosen arguments is not supported"
    )
    create_session: CreateSessionHook | Unsupported = Unsupported(
        "new sessions are named through their launch arguments"
    )
    extra_dir_args: ExtraDirArgsHook | Unsupported = Unsupported(
        "extra working directories are not supported"
    )
    supervisor_launch: SupervisorLaunchHook | Unsupported = Unsupported(
        "supervisor folder access uses launch arguments"
    )
    transcript_files: TranscriptFilesHook | Unsupported = Unsupported(
        "sessions are not stored as transcript files"
    )
    native_executable: Callable[[], str] | Unsupported = Unsupported(
        "native executable resolution is not installed"
    )
    current_session: Callable[[int, float], NativeRef | None] | Unsupported = Unsupported(
        "owned native process identity is not installed"
    )
    guard_resume: (
        Callable[[NativeRef, Mapping[str, str] | None], tuple[str, ...] | None] | Unsupported
    ) = Unsupported("native resume does not expose a preflight guard")
    restart_discard_options: tuple[str, ...] = ()
    # The harness in a conversation's HISTORY column, such as C→A→C; "" uses
    # the first letter of its label.
    letter: str = ""
    # Whether everything the harness starts may be stopped along with its
    # launcher.  False for a harness that can start a daemon other windows
    # share, which must outlive the window that happened to start it.
    contain_launch: bool = False
    interactive_command: Callable[[list[str]], list[str]] | Unsupported = Unsupported(
        "interactive launches use the configured command"
    )
    rule_arguments: Callable[[list[str], str, int, Path, str], None] | Unsupported = Unsupported(
        "launch rule arguments are not supported"
    )
    rule_environment: Callable[[list[Path]], dict[str, str] | None] | Unsupported = Unsupported(
        "launch rules need no environment override"
    )
    attach_rules: Callable[[list[str], Session, ExitStack], bool] | Unsupported = Unsupported(
        "launch rules need no pre-attachment"
    )
    # Returns a structured, immutable plan; planning must never mutate native storage.
    plan_delete: DeletePlanHook | Unsupported = Unsupported(
        "permanent native deletion is not supported"
    )
    resolve_delete: ResolveHook | Unsupported = Unsupported(
        "deletion uses the ordinary native resolver"
    )
    execute_delete: ExecuteDeleteHook | Unsupported = Unsupported("native deletion is unavailable")

    def __post_init__(self) -> None:
        if not self.label.strip() or not self.short_label.strip():
            raise ValueError("harness labels must not be empty")
        if len(self.short_label) > 16:
            raise ValueError("harness short_label must be at most 16 characters")
        if len(self.letter) > 1:
            raise ValueError("harness letter must be a single character")
        if not isinstance(self.order, int) or isinstance(self.order, bool):
            raise ValueError("harness order must be an integer")
        if not isinstance(self.home, Path):
            raise ValueError("harness home must be a Path")
        if not self.default_command or not all(
            isinstance(value, str) and value for value in self.default_command
        ):
            raise ValueError("harness default_command must contain non-empty strings")
        if not all(isinstance(value, str) and value for value in self.dangerous_args):
            raise ValueError("harness dangerous_args must contain non-empty strings")
        if not self.source_kinds or not all(
            isinstance(value, SourceKind) for value in self.source_kinds
        ):
            raise ValueError("harness source_kinds must contain SourceKind values")
        if (
            not self.id_patterns
            or not isinstance(self.id_patterns, tuple)
            or not all(
                isinstance(pattern, Pattern) and isinstance(pattern.pattern, bytes)
                for pattern in self.id_patterns
            )
        ):
            raise ValueError("harness id_patterns must contain compiled byte patterns")
        if not isinstance(self.scratch_patterns, tuple) or not all(
            isinstance(pattern, Pattern) and isinstance(pattern.pattern, str)
            for pattern in self.scratch_patterns
        ):
            raise ValueError("harness scratch_patterns must contain compiled text patterns")
        if not isinstance(self.budget, BudgetPolicy):
            raise ValueError("harness budget must be a BudgetPolicy")
        if not isinstance(self.liveness_source_kinds, frozenset) or not all(
            isinstance(value, SourceKind) for value in self.liveness_source_kinds
        ):
            raise ValueError("harness liveness source kinds must contain SourceKind values")
        if not isinstance(self.liveness_executables, frozenset) or not all(
            isinstance(value, str) and value.strip() and value == value.casefold()
            for value in self.liveness_executables
        ):
            raise ValueError("harness liveness executables must be lowercase non-empty strings")
        if not isinstance(self.inspect_liveness, Unsupported) and not (
            self.liveness_source_kinds.issubset(self.source_kinds)
        ):
            raise ValueError("harness liveness source kinds must be declared source kinds")
        if not isinstance(self.restart_discard_options, tuple) or not all(
            isinstance(value, str) and value.startswith("-") and len(value) > 1
            for value in self.restart_discard_options
        ):
            raise ValueError("restart discard options must be a tuple of option names")
        required = (
            self.read,
            self.write,
            self.resolve,
            self.availability,
            self.checkpoint,
            self.change_status,
        )
        optional = (
            self.plan_delete,
            self.resolve_delete,
            self.execute_delete,
            self.discover,
            self.rediscover,
            self.resume_args,
            self.resume_name_args,
            self.publish_name,
            self.inspect_liveness,
            self.prepare_target,
            self.upgrade_storage,
            self.read_since,
            self.pasted_contents,
            self.injected_prompt,
            self.new_session_args,
            self.create_session,
            self.extra_dir_args,
            self.supervisor_launch,
            self.transcript_files,
            self.native_executable,
            self.current_session,
            self.guard_resume,
            self.interactive_command,
            self.rule_arguments,
            self.rule_environment,
            self.attach_rules,
        )
        if not all(callable(hook) or isinstance(hook, Unsupported) for hook in required + optional):
            raise ValueError("harness capabilities must be callable or Unsupported")
        for hook in required + optional:
            if isinstance(hook, Unsupported) and not hook.reason.strip():
                raise ValueError("unsupported capability reason must not be empty")
