"""A shared request budget for a conversational root task and its child workers."""
from contextvars import ContextVar
from time import time

from agent.runtime_snapshot import RuntimeSnapshot
from storage.research_experiments import ExperimentStopped

ACTIVE = ContextVar('dialogue_budget', default=None)
BINDING = ContextVar('dialogue_binding', default=(None,None))
MEMORY_REFERENCES = ContextVar('dialogue_memory_references', default=None)


class BudgetedModel:
    def __init__(self, budget, snapshot, structured=None):
        self.budget = budget
        self.snapshot = snapshot
        self.structured = structured

    def with_structured_output(self, *args, **kwargs):
        return BudgetedModel(self.budget, self.snapshot, (args, kwargs))

    def invoke(self, messages, *args, **kwargs):
        from agent.llm_runtime import analysis_llm
        from api import provenance, tasks
        from storage.runtime_versions import save_immutable

        remaining = self.budget.remaining()
        runtime = RuntimeSnapshot.model_validate({
            **self.snapshot.model_dump(), 'retries': 0,
            'read_timeout': min(self.snapshot.read_timeout, remaining),
        })
        provenance.transaction(lambda session: save_immutable(session, runtime))
        current = tasks.CURRENT_TASK.get() or {}
        operation, version_id = BINDING.get()
        if current.get('type') == 'paper_analysis':
            operation, version_id = 'analysis', current.get('agent_version_id')
        entry = {'task_id':current.get('id'), 'runtime_snapshot_id':runtime.id,
                 'operation':operation, 'agent_version_id':version_id or current.get('agent_version_id'),
                 'started_at':time(), 'status':'pending'}
        references = MEMORY_REFERENCES.get()
        if references:
            entry.update(references)
        index = self.budget.reserve(entry)
        try:
            # Only the physical invocation uses this instance's timeout and zero SDK retries.
            token = ACTIVE.set(None)
            try:
                with analysis_llm(runtime_snapshot=runtime) as model:
                    if self.structured:
                        schema_args, schema_kwargs = self.structured
                        model = model.with_structured_output(*schema_args, **schema_kwargs)
                    self.budget.remaining()
                    result = model.invoke(messages, *args, **kwargs)
            finally:
                ACTIVE.reset(token)
            self.budget.remaining()
        except Exception as exc:
            self.budget.finish(index, 'failed', getattr(exc, 'code', None) or type(exc).__name__)
            raise
        self.budget.finish(index, 'completed')
        return result


class RunBudget:
    def __init__(self, root, deadline, limit):
        self.root = root
        self.deadline = deadline
        self.limit = limit

    def remaining(self):
        remaining = self.deadline - time()
        if remaining <= 0:
            raise ExperimentStopped('EXPERIMENT_DEADLINE_EXCEEDED')
        return remaining

    def reserve(self, entry):
        from api import tasks
        self.remaining()
        history = tasks.get_task(self.root)['model_requests']
        if len(history) >= self.limit:
            raise ExperimentStopped('EXPERIMENT_BUDGET_EXHAUSTED')
        tasks.update_task(self.root, model_requests=[*history, entry])
        return len(history)

    def finish(self, index, status, error_code=None):
        from api import tasks
        history = tasks.get_task(self.root)['model_requests']
        history[index].update(status=status, finished_at=time(), error_code=error_code)
        tasks.update_task(self.root, model_requests=history)
