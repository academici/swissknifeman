"""Public Python client for campaign control, event observation and run reports.

Use `with connect(profile="hub") as client:`, then `client.ask(GetRun(run_id))`.
Commands use `client.dispatch` and accept a caller-owned idempotency key for retries.
The same operations work with an existing embedded SkmClient.
"""

from skm.application_bus.client import QueryMeta, SkmClient
from skm.bootstrap.sdk import connect
from skm.kernel.errors import SkmError
from skm.modules.context.public import AssembleContext
from skm.modules.execution.public import (
    AnswerDecisionRequest,
    ApproveRevision,
    CancelRun,
    DrainAutopilot,
    ExplainAutopilot,
    GetAutopilotStatus,
    GetRun,
    GetTask,
    GetTaskLiveControl,
    ListDecisionRequests,
    ListRuns,
    ListTasks,
    PauseAutopilot,
    ResumeRun,
    RunAdhoc,
    StartAutopilot,
    StartRun,
    SteerTask,
    StopAutopilot,
    ValidateForExecution,
)
from skm.modules.exports.public import RenderRunReport
from skm.modules.knowledge.public import Remember, SearchMemory
from skm.modules.planning.public import CreatePlan, GetPlan, ListPlans
from skm.modules.workspace.public import ListProjects, ListWorkspaces

__all__ = [
    "AnswerDecisionRequest",
    "ApproveRevision",
    "AssembleContext",
    "CancelRun",
    "CreatePlan",
    "DrainAutopilot",
    "ExplainAutopilot",
    "GetAutopilotStatus",
    "GetPlan",
    "GetRun",
    "GetTask",
    "GetTaskLiveControl",
    "ListDecisionRequests",
    "ListPlans",
    "ListProjects",
    "ListRuns",
    "ListTasks",
    "ListWorkspaces",
    "PauseAutopilot",
    "QueryMeta",
    "Remember",
    "RenderRunReport",
    "ResumeRun",
    "RunAdhoc",
    "SearchMemory",
    "SkmClient",
    "SkmError",
    "StartAutopilot",
    "StartRun",
    "SteerTask",
    "StopAutopilot",
    "ValidateForExecution",
    "connect",
]
