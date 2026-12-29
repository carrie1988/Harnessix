"""`spec/` 中的文件与代码中的合同一致。"""

from pathlib import Path

from scripts.generate_specs import CONTRACTS, check_specs, main

ROOT = Path(__file__).parents[2]


def test_committed_specs_match_current_contracts() -> None:
    assert check_specs(ROOT / "spec") == []


def test_every_kind_of_difference_is_reported(tmp_path: Path) -> None:
    assert main(["--output", str(tmp_path)]) == 0
    assert check_specs(tmp_path) == []
    changed, missing = sorted(CONTRACTS)[:2]
    (tmp_path / f"{changed}.schema.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / f"{missing}.schema.json").unlink()
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested/removed-v1.schema.json").write_text("{}\n", encoding="utf-8")
    assert check_specs(tmp_path) == [
        f"已提交合同内容漂移：{changed}.schema.json",
        f"已提交合同缺少生成文件：{missing}.schema.json",
        "已提交合同多出未生成文件：nested/removed-v1.schema.json",
    ]
    assert main(["--check", "--output", str(tmp_path)]) == 1
