"""评测机的设置：各种程序与数据的位置，以及要比较的两个版本。"""

import os
import tomllib
from pathlib import Path
from typing import Self

from agentweft_eval import EvaluationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

# 指出设置文件位置的环境变量。
VARIABLE = "HARNESSIX_BENCHMARK"


class _Section(BaseModel):
    """设置文件中的一部分，不接受写错的名称。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Version(_Section):
    """参与比较的一个版本。

    Attributes:
        version: 版本号。
        bundle: 离线安装包，含 Python 与全部依赖。
        code: 提供 Harbor 适配代码的仓库目录，必须与安装包的版本相同。
    """

    version: str
    bundle: Path
    code: Path


class Settings(_Section):
    """一台评测机的设置。

    Attributes:
        harbor: Harbor 命令。
        swebench: 官方判分命令。
        dataset: 官方判分使用的完整数据集。
        tasks: 任务目录。
        cases: 要完成的任务，默认为全部开发集。
        work: 保存运行结果与判分的目录。
        product_config: 产品配置，决定使用的模型，两个版本相同。
        model_relay: 任务容器断网，经它访问模型服务，格式为 `监听地址=目标地址`。
        compose: 附加的 Compose 文件。
        variables: Compose 文件使用的环境变量。
        workers: 官方判分的并发数。
        concurrency: 同时执行的任务数。
        candidate: 新版本。
        baseline: 旧版本。
    """

    harbor: Path
    swebench: Path
    dataset: Path
    tasks: Path
    cases: Path = Path(__file__).with_name("dev.jsonl")
    work: Path
    product_config: Path
    model_relay: str
    compose: tuple[Path, ...]
    variables: dict[str, str]
    workers: int = Field(default=4, ge=1)
    concurrency: int = Field(default=4, ge=1)
    candidate: Version
    baseline: Version

    @property
    def jobs(self) -> Path:
        """保存 Harbor 运行结果的目录。"""
        return self.work / "jobs"

    @property
    def marks(self) -> Path:
        """官方判分的结果。"""
        return self.work / "marks.jsonl"

    @classmethod
    def load(cls) -> Self:
        """读取环境变量指定的 TOML 文件。

        Returns:
            设置。

        Raises:
            EvaluationError: 没有指定，或内容不正确。
        """
        path = os.environ.get(VARIABLE)
        if not path:
            raise EvaluationError("settings_missing", f"请用环境变量 {VARIABLE} 指定设置文件")
        try:
            return cls.model_validate(tomllib.loads(Path(path).read_text(encoding="utf-8")))
        except ValidationError as error:
            raise EvaluationError("settings_invalid", f"{path} 不正确：{error}") from None
