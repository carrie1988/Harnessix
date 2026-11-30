from harnessix.patches.batch_bridge_contracts import (
    ManagedPatchBatchOutput,
)


def test_maximum_escaped_paths_remain_within_public_budget():
    from harnessix.patches.batch_bridge_contracts import MAX_BATCH_OUTPUT_BYTES, BatchFileOutput

    files = tuple(
        BatchFileOutput(
            path="/".join(['"' * 250] * 4) + f"{i}.py",
            state="applied",
            effect="applied",
            before_sha256="0" * 64,
            after_sha256="1" * 64,
        )
        for i in range(16)
    )
    result = ManagedPatchBatchOutput(
        phase="finished", stop_reason="completed", effect="applied", files=files
    )
    assert len(result.model_dump_json().encode()) < MAX_BATCH_OUTPUT_BYTES
