import pytest
import ai.sesstitle as mod

CASES = [
    ("sst_user_priority", (1,)),
    ("sst_same_name_order", (1,)),
    ("sst_delete_block", (1,)),
    ("sst_truncate_width", (1,)),
    ("sst_request_dedupe", (1,)),
    ("sst_order_fixed", (1,)),
    ("load_sesstitle", (1,)),
    ("build_sesstitle", (1,)),
    ("render_sesstitle", (1,)),
    ("validate_sesstitle", (1,)),
    ("metrics_sesstitle", (1,)),
    ("audit_sesstitle", (1,)),
    ("fallback_sesstitle", (1,)),
    ("determinism_sesstitle", (1,)),
    ("replay_sesstitle", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
