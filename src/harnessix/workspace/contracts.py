"""Workspace身份与租约：定义版本化数据合同及其跨字段一致性校验。"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import ConfigDict, Field, model_validator

from harnessix.domain.models import ContractModel
from harnessix.tools.contracts import Revision

# 路径语义所属的平台：决定路径的合法性规则与比较方式（Windows按大小写折叠）。
PlatformKind = Literal["posix", "windows"]
# 计划对一项资源的使用方式：`read`读取，`write`写入（补丁目标，可以尚不存在），`execute`执行
# （POSIX上要求文件带可执行位，Windows不检查）。
ResourceAccess = Literal["read", "write", "execute"]
# 观察到的资源种类；missing表示该路径当前不存在。
ResourceKind = Literal["file", "directory", "missing"]


# Workspace合同的公共基类：拒绝未知字段、不可变、严格类型，数值不接受NaN与无穷。
class WorkspaceContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# 计划要绑定的一项资源：哪个根（location，缺省是workspace，其余是外部根的名称）之下的哪条逻辑
# 相对路径，以何种方式使用。由规划方提出，快照捕获据此逐项观察。
class WorkspaceResourceRequest(WorkspaceContract):
    # 资源所在的根：`workspace`（缺省）或外部根的名称；小写字母开头，1 到 64 个字符。
    location: str = Field(default="workspace", pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    # 相对该根的逻辑路径，以`/`分隔，1 到 4096 个字符；捕获时规范化，`.`表示根本身。
    path: str = Field(min_length=1, max_length=4096)
    # 计划对该资源的使用方式。
    access: ResourceAccess


# 快照里登记的一个外部根：名称、根路径的摘要（path_digest）、根目录对象身份的摘要（identity）
# 与授予它的访问方式。由快照捕获写入，复核时重新打开同名根并比对。
# 校验器要求名称不是workspace，访问方式不重复并按read、write、execute排列。
class ExternalRoot(WorkspaceContract):
    # 外部根的名称，格式同`WorkspaceResourceRequest.location`，但不能是`workspace`。
    location: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    # 根路径的规范JSON摘要（Windows先按大小写折叠）；快照不记录明文路径。
    path_digest: Revision
    # 根目录对象身份的规范JSON摘要（POSIX是设备号与inode，Windows是卷序列号与File Index）。
    identity: Revision
    # 授予该根的访问方式，1 到 3 项，不重复，按read、write、execute排列。
    access: tuple[ResourceAccess, ...] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def unique_access(self) -> Self:
        """名称不得是workspace；访问方式不重复，并按read、write、execute的顺序排列。"""
        order = {"read": 0, "write": 1, "execute": 2}
        if (
            self.location == "workspace"
            or tuple(dict.fromkeys(self.access)) != self.access
            or tuple(sorted(self.access, key=order.__getitem__)) != self.access
        ):
            raise ValueError("外部根标识或访问模式无效")
        return self


# 对一项资源的一次观察，由快照捕获产生、随快照持久化。
# identity是计划所绑定身份的摘要：文件含对象身份与平台相关的元数据，目录只认是哪个目录及其权限、
# 不含成员，缺失资源由最近的已有目录加其下的路径构成。content_sha256只有文件才有。
# size对文件是字节数；计划快照里目录与缺失资源记0。
class WorkspaceResourceObservation(WorkspaceContract):
    # 资源所在的根，同请求。
    location: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    # 规范化后的逻辑路径。
    path: str = Field(min_length=1, max_length=4096)
    # 计划对该资源的使用方式，同请求。
    access: ResourceAccess
    # 观察到的种类；`missing`表示路径当前不存在（写目标可以如此）。
    kind: ResourceKind
    # 计划绑定身份的规范JSON摘要，见类上方的说明。
    identity: Revision
    # 文件正文的SHA-256；目录与缺失资源为`None`。
    content_sha256: Revision | None = None
    # 文件的字节数；目录与缺失资源为 0。
    size: int = Field(ge=0)

    @model_validator(mode="after")
    def content_matches_kind(self) -> Self:
        """只有文件带内容摘要；缺失资源的大小必须为0。"""
        if (self.content_sha256 is not None) != (self.kind == "file"):
            raise ValueError("只有文件观察可以携带内容摘要")
        if self.kind == "missing" and self.size != 0:
            raise ValueError("缺失资源大小必须为零")
        return self


# 第1代Workspace快照：一次计划所依赖的根、cwd与选定资源在某一时刻的观察。
# 由capture_workspace_snapshot产生并随执行计划持久化；执行前verify_workspace_snapshot重新捕获，
# 要求与它完全相同。workspace_id由平台、根路径摘要与根身份摘要导出。
# 校验器保证：外部根与资源有序且不重复、路径是规范形式、访问方式不超出外部根的授权、cwd作为目录
# 被绑定，并且revision等于其余字段的规范JSON摘要。
class WorkspaceSnapshot(WorkspaceContract):
    # 合同版本，固定为`harnessix.workspace-snapshot/v1`。
    spec_version: Literal["harnessix.workspace-snapshot/v1"] = "harnessix.workspace-snapshot/v1"
    # 路径语义所属的平台；决定路径规范化与比较键。
    platform: PlatformKind
    # Workspace标识：平台、根路径摘要与根身份摘要三者的规范JSON摘要；租约以它为键。
    workspace_id: Revision
    # Workspace根路径的规范JSON摘要（Windows先按大小写折叠）。
    root_path_digest: Revision
    # Workspace根目录对象身份的规范JSON摘要；根被换成另一个目录时不同。
    root_identity: Revision
    # 规范化的工作目录（相对Workspace根）；必须作为一项read目录资源出现在`resources`里。
    cwd: str = Field(min_length=1, max_length=4096)
    # 登记的外部根，至多 16 个，按名称升序。
    external_roots: tuple[ExternalRoot, ...] = Field(default=(), max_length=16)
    # 资源观察，至多 256 项，按根、路径比较键与访问方式升序。
    resources: tuple[WorkspaceResourceObservation, ...] = Field(default=(), max_length=256)
    # 快照算法名，固定为`selected-resources-sha256/v1`：只观察选定资源，用SHA-256摘要。
    algorithm: Literal["selected-resources-sha256/v1"] = "selected-resources-sha256/v1"
    # 除`spec_version`与本字段外全部字段的规范JSON摘要（`workspace_snapshot_revision`）。
    revision: Revision

    @model_validator(mode="after")
    def unique_resources(self) -> Self:
        """资源事实须通过两代快照共用的校验，且`revision`等于其余字段的摘要。"""
        from harnessix.workspace.snapshot_fields import validate_snapshot_resources

        validate_snapshot_resources(self)
        if self.revision != workspace_snapshot_revision(self):
            raise ValueError("Workspace Snapshot revision不一致")
        return self


# Workspace执行租约：某个宿主（owner_id）在expires_at（Unix时间，秒）之前独占一个Workspace的凭据。
# 由WorkspaceLeaseStore签发。fencing_token在租约易主、过期或释放后被重新取得时加一；
# 持有者在提交副作用之前用整份租约向Store确认它仍是当前的。租约只存在于Store的SQLite库里，
# 合同本身不持久化。
class WorkspaceLease(WorkspaceContract):
    # 合同版本，固定为`harnessix.workspace-lease/v1`。
    spec_version: Literal["harnessix.workspace-lease/v1"] = "harnessix.workspace-lease/v1"
    # 被租用的Workspace标识，64 位小写十六进制（`WorkspaceSnapshot.workspace_id`）。
    workspace_id: Revision
    # 持有者标识，1 到 128 个字符。
    owner_id: str = Field(min_length=1, max_length=128)
    # 防护令牌，从 1 开始只增不减；旧持有者的令牌小于当前值，其提交会被拒绝。
    fencing_token: int = Field(ge=1)
    # 过期时刻，Unix时间（秒），有限正数；到达后租约失效。
    expires_at: float = Field(gt=0, allow_inf_nan=False)


def workspace_snapshot_revision(snapshot: WorkspaceSnapshot) -> str:
    """计算第1代快照的`revision`：除`spec_version`与`revision`外全部字段的规范JSON的SHA-256。

    规范JSON的写法与`snapshot._digest`相同：键排序、紧凑分隔符、保留非ASCII字符、拒绝NaN。

    Args:
        snapshot: 第1代快照；可以是尚未完成校验的实例（校验器内部调用）。

    Returns:
        64 位小写十六进制摘要。

    Raises:
        PydanticSerializationError: 导出时出现序列化警告（`warnings="error"`）。
    """
    import hashlib
    import json

    payload = snapshot.model_dump(
        mode="json", exclude={"spec_version", "revision"}, warnings="error"
    )
    return hashlib.sha256(
        json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()
