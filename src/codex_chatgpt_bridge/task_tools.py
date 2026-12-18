"""Short MCP task operations, their validation models and advertised capabilities."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .config import ToolProfile
from .history_tools import HISTORY_TOOLS

Key = Annotated[str, Field(min_length=1, max_length=160)]
ID = Annotated[str, Field(min_length=1, max_length=96)]
PathArg = Annotated[str, Field(min_length=1, max_length=4096)]
Prompt = Annotated[str, Field(min_length=1, max_length=20000)]
ModelId = Annotated[
    str, Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
]


class Inputs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TurnSettings(Inputs):
    model: ModelId | None = Field(
        None,
        description="Optional Codex model ID for this turn only. Omit for the configured default.",
    )
    reasoning_effort: str | None = Field(
        None,
        min_length=1,
        max_length=40,
        pattern=r"^[a-z][a-z0-9_-]*$",
        description="Optional effort supported by the selected model, e.g. low, high or xhigh. "
        "Omit for the local default for this turn.",
    )


class SubmitOptions(TurnSettings):
    idempotency_key: Key | None = Field(
        None,
        description="Reuse this key on every retry of the same intent. Use a fresh key for "
        "intentional repeats.",
    )
    execution_timeout_s: float = Field(
        7200, gt=0, le=86400, description="Worker execution deadline, independent of HTTP."
    )
    wait_timeout_s: float | None = Field(
        None, gt=0, description="Legacy input. Submission returns a receipt immediately."
    )


class Start(SubmitOptions):
    cwd: PathArg
    prompt: Prompt | None = None


class Continue(SubmitOptions):
    bridge_session_id: ID = "latest"
    prompt: Prompt


class Submit(Continue):
    bridge_session_id: ID
    idempotency_key: Key


class Delegate(SubmitOptions):
    task: Prompt | None = None
    prompt: Prompt | None = Field(None, description="Legacy alias for task.")
    cwd: PathArg | None = None
    bridge_session_id: ID | None = None
    expected_result: str | None = Field(None, max_length=4000)


class Run(SubmitOptions):
    prompt: Prompt
    cwd: PathArg


class Import(Inputs):
    cwd: PathArg
    codex_session_id: ID
    idempotency_key: Key


class SessionId(Inputs):
    bridge_session_id: ID = "latest"


class Sessions(Inputs):
    limit: int = Field(50, ge=1, le=100)
    offset: int = Field(0, ge=0, le=1000000)


class TaskId(Inputs):
    task_id: ID


class Stage(Inputs):
    task: str = Field(min_length=1, max_length=6000, pattern=r"\S")
    acceptance: str = Field(min_length=1, max_length=3000, pattern=r"\S")


class ExperimentStart(TurnSettings):
    cwd: PathArg
    review_backend: Literal["codex", "chatgpt_chrome"] = "codex"
    conversation_url: str | None = Field(
        None, max_length=512, description="Bound ChatGPT conversation URL for chatgpt_chrome."
    )
    stages: list[Stage] | None = Field(
        None, min_length=1, max_length=32, description="Ordered stages for the two-Codex workflow."
    )
    first_task: str | None = Field(
        None,
        min_length=1,
        max_length=20000,
        pattern=r"\S",
        description="First instruction to execute in chatgpt_chrome mode.",
    )
    executor_model: ModelId | None = Field(
        None, description="Codex model for execution rounds. Omit for the project default."
    )
    reviewer_model: ModelId | None = Field(
        None, description="Codex model for review rounds. Omit for the project default."
    )
    max_reworks: int = Field(1, ge=0, le=10, description="Extra rounds per two-Codex stage.")
    deadline_at: str | None = Field(None, max_length=64, description="ISO time with timezone.")
    idempotency_key: Key


class ExperimentId(Inputs):
    experiment_id: ID


class Review(Inputs):
    verdict: Literal["pass", "rework", "blocked"]
    reason: str = Field(min_length=1, max_length=3000)
    evidence: str = Field(min_length=1, max_length=4000)
    next_action: str = Field(max_length=3000)

    @model_validator(mode="after")
    def check_decision(self):
        if not self.reason.strip() or not self.evidence.strip():
            raise ValueError("Supply a reason and evidence")
        if self.verdict != "pass" and not self.next_action.strip():
            raise ValueError("Supply the next action for rework or blocked")
        return self


class ExperimentDispatch(ExperimentId, TurnSettings):
    after_task_id: ID
    receipt: str = Field(
        pattern=r"^[0-9a-f]{32}$", description="Receipt in the Chrome notification."
    )
    action: Literal["continue", "pause", "complete"]
    conclusion: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    next_task: str | None = Field(
        None,
        min_length=1,
        max_length=20000,
        pattern=r"\S",
        description="Exact next Codex instruction for continue.",
    )

    @model_validator(mode="after")
    def check_next_task(self):
        if (self.action == "continue") != (self.next_task is not None):
            raise ValueError("Supply next_task exactly when action is continue")
        if self.action != "continue" and (
            self.model is not None or self.reasoning_effort is not None
        ):
            raise ValueError("Only continue accepts model and reasoning_effort")
        return self


class ExperimentResume(ExperimentId, TurnSettings):
    after_task_id: ID
    instruction: str = Field(min_length=1, max_length=3000, pattern=r"\S")


class Events(TaskId):
    cursor: str | None = Field(None, max_length=180)
    limit: int = Field(20, ge=1, le=50)


class Result(Events):
    limit: int = Field(8000, ge=1, le=16000)


class OrcaSubmit(Inputs):
    cwd: PathArg
    prompt: Prompt
    idempotency_key: Key
    execution_timeout_s: float = Field(7200, gt=0, le=86400)


class OrcaDiff(Result):
    path: PathArg | None = None
    snapshot_id: ID | None = None


class OrcaFile(Result):
    path: PathArg
    snapshot_id: ID


class JobId(Inputs):
    job_id: ID


class JobLogs(JobId):
    cursor: int = Field(0, ge=0, le=2**53 - 1)
    limit: int = Field(4000, ge=1, le=16000)


class JobList(Inputs):
    cwd: PathArg | None = None
    active_only: bool = False
    offset: int = Field(0, ge=0, le=2**53 - 1)
    limit: int = Field(50, ge=1, le=100)


class ExecutionMode(Inputs):
    execution_mode: Literal["codex", "gpu"] = Field(
        "codex", description="Only use gpu for authorized GPU work in a GPU-enabled project."
    )
    gpu_ids: list[Annotated[int, Field(ge=0, le=65535)]] = Field(
        default_factory=list,
        max_length=32,
        description="With gpu, specify distinct physical indices from gpu_status in CUDA order.",
    )

    @model_validator(mode="after")
    def validate_devices(self):
        if (self.execution_mode == "gpu") != bool(self.gpu_ids) or len(set(self.gpu_ids)) != len(
            self.gpu_ids
        ):
            raise ValueError("GPU mode requires distinct gpu_ids; omit devices for codex mode")
        return self


class Command(ExecutionMode):
    cwd: PathArg
    argv: list[str] = Field(min_length=1, max_length=128)
    timeout_s: int = Field(15, ge=1, le=60)
    idempotency_key: Key | None = None
    summary: str | None = Field(None, min_length=1, max_length=200)


class BackgroundCommand(Command):
    idempotency_key: Key
    timeout_s: int = Field(3600, ge=1, le=86400)
    interactive: bool = False


class Stdin(JobId):
    text: str = Field("", max_length=8192)
    close: bool = False


class FilePath(Inputs):
    path: PathArg


class Directory(FilePath):
    offset: int = Field(0, ge=0, le=2**53 - 1)
    limit: int = Field(100, ge=1, le=200)


class Artifacts(Directory):
    pattern: str = Field("*", min_length=1, max_length=200)


class Patch(FilePath):
    old_text: str = Field(min_length=1, max_length=400000)
    new_text: str = Field(max_length=400000)


class Checkout(Inputs):
    cwd: PathArg


class Diff(Checkout):
    path: PathArg | None = None
    staged: bool = False
    cursor: int = Field(0, ge=0, le=2**53 - 1)
    limit: int = Field(8000, ge=1, le=16000)


LOCAL_TOOLS = {
    "list_directory": (Directory, "List directory", "Page readable entries in one directory."),
    "file_stat": (FilePath, "Inspect a path", "Get type, size and modification time."),
    "apply_patch": (
        Patch,
        "Edit one file",
        "Replace one unique exact old_text in a readable, "
        "writable UTF-8 file. Include context to disambiguate.",
    ),
    "artifact_list": (
        Artifacts,
        "List project artifacts",
        "Recursively page readable files under path, filtered by filename glob, e.g. *.csv.",
    ),
    "git_status": (Checkout, "Git status", "List changes at an authorized checkout root."),
    "git_diff": (
        Diff,
        "Git diff",
        "Page tracked changes at a checkout root. Set staged for "
        "index vs HEAD. Optional path is one relative file.",
    ),
    "system_status": (Inputs, "System status", "Inspect CPU, memory and disk usage."),
    "gpu_status": (Inputs, "GPU status", "Inspect NVIDIA GPU load and memory if available."),
}
COMMAND_TOOLS = {
    "command_run": (
        Command,
        "Run a short command",
        "Run authorized argv in an absolute cwd. Defaults to Codex. Network and "
        "project Git writes enabled by default. GPU needs explicit gpu_ids and local opt-in. "
        "Wait for exit and redacted output. Reuse the key on retry.",
    ),
    "command_start": (
        BackgroundCommand,
        "Start a command",
        "Run authorized argv in the background. Defaults to Codex. Network and "
        "project Git writes enabled by default. GPU needs explicit gpu_ids and local opt-in. "
        "Reuse the key on retry. Poll project_job_status/logs/result. "
        "Enable interactive for command_stdin.",
    ),
    "command_stdin": (
        Stdin,
        "Send command input",
        "Wait for project_job_status.stdin_ready. Send exact text to an interactive direct job. "
        "Include any newline. Set close to signal EOF. Do not send secrets.",
    ),
}
TOOLS = {
    "project_job_list": (
        JobList,
        "List jobs",
        "Page recent authorized jobs, newest first. "
        "Optionally filter by project cwd or active_only.",
    ),
    "experiment_dispatch": (
        ExperimentDispatch,
        "Dispatch the next experiment task or close the run",
        "After reading the completed task and its jobs, record your conclusion. Use continue "
        "with next_task in the same executor session. Choose model and reasoning_effort for "
        "the next task's difficulty on continue. Use pause when "
        "human input is needed, or complete when the goal is met. Use the notification's "
        "experiment_id, after_task_id and receipt. Identical retries return the original result.",
    ),
    "experiment_resume": (
        ExperimentResume,
        "Resume a paused experiment with a human decision",
        "Only after the user explicitly authorizes another execution round. Pass the paused "
        "current_task_id as after_task_id and their decision. For chatgpt_chrome, choose model "
        "and reasoning_effort for the resumed task. Retry with the same settings.",
    ),
    "experiment_start": (
        ExperimentStart,
        "Start a staged experiment",
        "For an explicitly requested staged workflow. Default: two local Codex roles. "
        "For ChatGPT-directed work select chatgpt_chrome and provide conversation_url and "
        "first_task. Choose model and reasoning_effort for the first task's difficulty. "
        "These turn overrides apply only to chatgpt_chrome. For two local roles provide "
        "ordered stages with acceptance criteria. "
        "Save experiment_id. For an ordinary "
        "delegation use codex_delegate.",
    ),
    "experiment_status": (
        ExperimentId,
        "Inspect a staged experiment",
        "Return stages, execution and review history, jobs and current human requests.",
    ),
    "experiment_stop": (
        ExperimentId,
        "Stop subsequent experiment rounds",
        "Stop further handoffs. An already running turn or job may finish.",
    ),
    "orca_task_submit": (
        OrcaSubmit,
        "Dispatch a Codex task through Orca",
        "Use when the user explicitly chooses Orca. Starts a Codex worker in a new worktree "
        "with the host's Orca permissions. Reuse the key on retries. Save task_id.",
    ),
    "orca_task_output": (
        Result,
        "Read Orca worker output",
        "Read captured Orca output for a task. Use next_cursor to page the current capture; "
        "omit cursor to inspect the latest output.",
    ),
    "codex_task_diff": (
        OrcaDiff,
        "Read task changes for review",
        "Read a fixed Orca task snapshot and the list of changed files. Supply a relative "
        "path to page that file's diff. Save snapshot_id for codex_task_read_file.",
    ),
    "codex_task_read_file": (
        OrcaFile,
        "Read a file from a task snapshot",
        "Read source or tests by relative path and the snapshot_id from codex_task_diff.",
    ),
    "project_job_status": (
        JobId,
        "Inspect experiment job",
        "Get command status and absolute deadline.",
    ),
    "project_job_logs": (
        JobLogs,
        "Read experiment progress",
        "Read bounded redacted output from a character cursor.",
    ),
    "project_job_result": (
        JobId,
        "Get experiment result",
        "Get exit code and final output. Poll until ready.",
    ),
    "project_job_cancel": (
        JobId,
        "Cancel experiment job",
        "Request termination of this background command.",
    ),
    "codex_session_start": (
        Start,
        "Open project session",
        "Create a durable collaboration session. An optional prompt queues the first task. "
        "Save the returned IDs.",
    ),
    "codex_task_submit": (
        Submit,
        "Submit project task",
        "Queue one turn in an existing session. Use a stable idempotency_key on retries, "
        "then poll status/events/result.",
    ),
    "codex_task_status": (
        TaskId,
        "Get task status",
        "Return the current state, timestamps, attempt ID and pending_approvals. Report human "
        "decisions needed to the user. An interrupted "
        "attempt requires local review.",
    ),
    "codex_task_events": (
        Events,
        "Read task progress",
        "Read incremental public output, tool types and state changes. Pass next_cursor "
        "back to poll.",
    ),
    "codex_task_result": (
        Result,
        "Read task result",
        "Return status immediately. After success, retrieve final text by character pages "
        "until next_cursor is null.",
    ),
    "codex_task_reconcile": (
        TaskId,
        "Reconcile interrupted task",
        "Check a stopped attempt against its exact native turn. Release the lock only on evidence.",
    ),
    "codex_task_cancel": (
        TaskId,
        "Cancel project task",
        "Explicitly cancel queued or running work. Poll until cancelled, succeeded, failed "
        "or interrupted.",
    ),
    "codex_session_continue": (
        Continue,
        "Continue project session",
        "Queue a follow-up in the same native conversation. Reuse the key on retries.",
    ),
    "codex_session_import": (
        Import,
        "Import existing conversation",
        "Explicitly register an authorized native Codex thread by UUID and verified "
        "project. Does not execute it.",
    ),
    "codex_session_list": (
        Sessions,
        "List bridge sessions",
        "List authorized sessions, including registrations that have not started a Codex process.",
    ),
    "codex_session_status": (
        SessionId,
        "Inspect bridge session",
        "Look up a bridge or registered native ID, its scope and its most recent task IDs.",
    ),
    "codex_delegate": (
        Delegate,
        "Delegate a project task",
        "Submit one user-authorized local project task. Returns a durable receipt "
        "immediately. Use the same key on retry and codex_task_result for final text. "
        "For background experiments, check project_job_status for started_at before reporting "
        "that a job has started.",
    ),
    "codex_task_run": (
        Run,
        "Run local project task",
        "Queue a project task and return its session and task IDs. Retrieve completion with "
        "codex_task_result.",
    ),
}
READ_ONLY = {
    *(LOCAL_TOOLS.keys() - {"apply_patch"}),
    "project_job_list",
    "experiment_status",
    "orca_task_output",
    "codex_task_diff",
    "codex_task_read_file",
    "project_job_status",
    "project_job_logs",
    "project_job_result",
    "codex_task_status",
    "codex_task_events",
    "codex_task_result",
    "codex_session_list",
    "codex_session_status",
}


ORCA_TOOLS = {"orca_task_submit", "orca_task_output", "codex_task_diff", "codex_task_read_file"}


def task_names(profile, orca_enabled=False):
    return [
        name
        for name in TOOLS
        if (profile == "full" or name != "codex_task_run")
        and (orca_enabled or name not in ORCA_TOOLS)
    ]


def definitions(registry=TOOLS):
    result = [
        {
            "name": name,
            "title": title,
            "description": description,
            "inputSchema": model.model_json_schema(),
            "annotations": {
                "readOnlyHint": name in READ_ONLY,
                "destructiveHint": name not in READ_ONLY,
                "openWorldHint": name
                in {
                    *COMMAND_TOOLS,
                    "experiment_start",
                    "experiment_resume",
                    "experiment_dispatch",
                    "codex_task_submit",
                    "codex_session_continue",
                    "codex_session_start",
                    "codex_delegate",
                    "codex_task_run",
                    "orca_task_submit",
                },
            },
        }
        for name, (model, title, description) in registry.items()
    ]
    for tool in result:
        if tool["name"] == "experiment_dispatch":
            tool["annotations"]["idempotentHint"] = True
        if tool["name"] in {
            "codex_delegate",
            "codex_task_run",
            "codex_session_continue",
            "codex_task_submit",
        }:
            tool["outputSchema"] = {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "bridge_session_id": {"type": "string"},
                    "codex_session_id": {"type": ["string", "null"]},
                    "status": {"type": "string"},
                },
                "required": ["task_id", "bridge_session_id", "codex_session_id", "status"],
                "additionalProperties": True,
            }
    return result


def visible_tool_names(
    enable_codex_tasks: bool,
    *,
    tool_profile: ToolProfile = "full",
    history_enabled: bool = False,
    local_grant_admin: bool = False,
    orca_enabled: bool = False,
    directory_grants_enabled: bool = False,
) -> set[str]:
    """Return the tool names visible to ChatGPT for the selected profile."""

    names = {"bridge_status"}
    if tool_profile == "full":
        names.update(
            {
                "set_bridge_mode",
                "grant_path",
                "revoke_grant",
                "list_grants",
                "search_files",
                "read_file",
                "write_file",
            }
        )
        names.update(LOCAL_TOOLS)
        if enable_codex_tasks:
            names.update(COMMAND_TOOLS)
        if directory_grants_enabled:
            names.add("grant_directory")
    if enable_codex_tasks:
        names.update(task_names(tool_profile, orca_enabled))
    if local_grant_admin:
        names.difference_update({"set_bridge_mode", "grant_path", "revoke_grant"})
    if history_enabled:
        names.update(HISTORY_TOOLS)
    return names
