"""DelegationService — delegates workflow execution to an external engine (Trama)."""

import httpx

from ritesmith.core.exceptions import RiteSmithError
from ritesmith.workflows.base import WorkflowEngineAdapter


class SubmissionUnknown(RiteSmithError):
    """The executor may have accepted the request before its reply was lost."""


class DelegationService:
    def __init__(self, adapter: WorkflowEngineAdapter):
        self.adapter = adapter

    async def delegate(self, definition: dict, input_data: dict | None = None) -> str:
        """Submit workflow and return the external execution_id."""
        try:
            receipt = await self.adapter.submit_workflow(definition, input_data)
        except httpx.HTTPStatusError as e:
            if e.response.status_code >= 500:
                raise SubmissionUnknown("Workflow acceptance unconfirmed") from e
            raise RiteSmithError(f"Workflow rejected (HTTP {e.response.status_code})") from e
        except (httpx.TransportError, TimeoutError) as e:
            raise SubmissionUnknown("Workflow acceptance unconfirmed") from e
        except Exception as e:
            raise RiteSmithError(f"Workflow delegation failed: {e}") from e
        if not isinstance(receipt, str) or not receipt.strip():
            raise SubmissionUnknown("Missing workflow execution receipt")
        return receipt

    async def get_status(self, external_execution_id: str) -> dict:
        try:
            return await self.adapter.get_status(external_execution_id)
        except Exception as e:
            raise RiteSmithError(f"Failed to get workflow status: {e}") from e
