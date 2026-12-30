"""Starting the lookup workflow that every request for a dataset shares."""

from temporalio import activity
from temporalio.exceptions import WorkflowAlreadyStartedError

from servicex_orchestrator.models import StartLookupInput

LOOKUP_WORKFLOW_TYPE = "DatasetLookupWorkflow"


def lookup_workflow_id(dataset_id: int) -> str:
    """One lookup per dataset row, not per DID: a request for a DID whose old row went
    stale gets a new row, and must not join the old row's lookup."""
    return f"dataset-{dataset_id}"


@activity.defn
async def start_dataset_lookup(input: StartLookupInput) -> None:
    """Start the shared lookup, or join the one already running, and subscribe.

    Signal-with-start on a deterministic workflow id is what makes N concurrent
    requests for one DID share a single lookup (plan §4.1 step 3).
    """
    workflow_id = lookup_workflow_id(input.lookup.dataset_id)
    activity.logger.info(
        "Subscribing %s to dataset lookup %s",
        input.subscriber_workflow_id,
        workflow_id,
    )
    client = activity.client()
    try:
        await client.start_workflow(
            LOOKUP_WORKFLOW_TYPE,
            input.lookup,
            id=workflow_id,
            task_queue=activity.info().task_queue,
            start_signal="subscribe",
            start_signal_args=[input.subscriber_workflow_id],
        )
    except WorkflowAlreadyStartedError:
        # A real server signals the running lookup instead of raising this, but
        # the time-skipping test server raises it. If the lookup closes before
        # this signal lands, the signal fails and the activity retry starts over.
        await client.get_workflow_handle(workflow_id).signal(
            "subscribe", input.subscriber_workflow_id
        )
