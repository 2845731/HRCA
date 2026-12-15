"""正式答案契约：根因与传播边都必须携带可回放的 SQL 证据。"""

from typing import Literal

from pydantic import Field
from contracts.agent_output import FaultKind, StrictModel


LOCAL_FORMAT = "local_no_claim_v1"


class LocalEvidence(StrictModel):
    kind: Literal["metric", "trace", "log"]
    sql: str = Field(min_length=1)


class LocalRootCause(StrictModel):
    service: str = Field(min_length=1)
    fault_kind: FaultKind
    evidence: list[LocalEvidence] = Field(min_length=1)


class LocalPropagation(StrictModel):
    from_service: str = Field(alias="from", min_length=1)
    to: str = Field(min_length=1)
    evidence: list[LocalEvidence] = Field(min_length=1)


class LocalAgentRCAOutput(StrictModel):
    root_causes: list[LocalRootCause]
    propagation: list[LocalPropagation]
