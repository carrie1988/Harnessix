"""私有纯声明夹具，不认证Session、不签发Writer或执行授权。"""


def test_original_budget_default_has_declared_float_type_without_changing_limit():
    from harnessix.thread.models import Budget

    budget = Budget()
    assert type(budget.timeout_seconds) is float and budget.timeout_seconds == 120
    assert Budget.model_validate({"timeout_seconds": 120}, strict=True) == budget
