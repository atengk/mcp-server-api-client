"""运行环境健康自检探针 (--check / --doctor) 模块。

@author Ateng
@since 2026-12-03
"""

from __future__ import annotations

import importlib
import importlib.metadata
import sys
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from mcp_server_api_client.config import ServerConfig

REQUIRED_PACKAGES: tuple[str, ...] = ("mcp", "httpx", "websockets", "pydantic")
MIN_PYTHON_VERSION: tuple[int, int] = (3, 11)


class PythonCheckResult(BaseModel):
    """Python 运行时版本校验结果。"""

    model_config = ConfigDict(frozen=True)

    ok: bool = Field(description="Python 版本是否满足最低要求")
    version: str = Field(description="当前 Python 版本字符串")
    minimum: str = Field(description="要求的最低 Python 版本")


class PackageCheckResult(BaseModel):
    """单个核心依赖包可导入性校验结果。"""

    model_config = ConfigDict(frozen=True)

    ok: bool = Field(description="依赖包是否可成功导入")
    version: str | None = Field(default=None, description="已安装的发行包版本号")
    error: str | None = Field(default=None, description="导入失败时的诊断信息")


class DependenciesCheckResult(BaseModel):
    """核心依赖集合自检汇总结果。"""

    model_config = ConfigDict(frozen=True)

    ok: bool = Field(description="全部核心依赖是否均可用")
    packages: dict[str, PackageCheckResult] = Field(
        default_factory=dict,
        description="按包名索引的依赖校验明细",
    )


class TempDirCheckResult(BaseModel):
    """临时落盘目录可写性校验结果。"""

    model_config = ConfigDict(frozen=True)

    ok: bool = Field(description="目录是否可创建并正常读写")
    path: str = Field(description="目标临时目录路径")
    error: str | None = Field(default=None, description="读写失败时的错误描述")


class DoctorReport(BaseModel):
    """环境自检诊断报告模型。"""

    model_config = ConfigDict(frozen=True)

    status: Literal["ok", "error"] = Field(description="整体状态标识：ok 或 error")
    exit_code: int = Field(description="对应 CLI 退出码：0 表示健康，1 表示存在异常")
    python: PythonCheckResult = Field(description="Python 版本检查详情")
    dependencies: DependenciesCheckResult = Field(description="核心依赖检查详情")
    temp_dir: TempDirCheckResult = Field(description="临时目录可写性检查详情")

    def to_json(self) -> str:
        """序列化为面向 stdout 输出的格式化 JSON 字符串。

        Returns:
            缩进排版的 UTF-8 JSON 文本。
        """
        return self.model_dump_json(indent=2)


def _check_python() -> PythonCheckResult:
    ver_info = sys.version_info
    current = f"{ver_info.major}.{ver_info.minor}.{ver_info.micro}"
    minimum = f"{MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]}"
    ok = (ver_info.major, ver_info.minor) >= MIN_PYTHON_VERSION
    return PythonCheckResult(ok=ok, version=current, minimum=minimum)


def _check_dependencies() -> DependenciesCheckResult:
    packages: dict[str, PackageCheckResult] = {}
    all_ok = True
    for name in REQUIRED_PACKAGES:
        try:
            importlib.import_module(name)
            pkg_version = importlib.metadata.version(name)
            packages[name] = PackageCheckResult(ok=True, version=pkg_version)
        except Exception as exc:
            all_ok = False
            packages[name] = PackageCheckResult(ok=False, error=str(exc))
    return DependenciesCheckResult(ok=all_ok, packages=packages)


def _check_temp_dir(config: ServerConfig) -> TempDirCheckResult:
    target = config.temp_dir
    probe_file = target / f".doctor-probe-{uuid.uuid4().hex}"
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink(missing_ok=True)
        return TempDirCheckResult(ok=True, path=target.as_posix())
    except OSError as exc:
        return TempDirCheckResult(ok=False, path=target.as_posix(), error=str(exc))


def run_doctor(config: ServerConfig) -> DoctorReport:
    """执行 Python 运行时、核心依赖与临时目录可写性自检。

    Args:
        config: 当前解析得到的服务端配置。

    Returns:
        包含各项探针结果与退出码的 DoctorReport 实例。
    """
    python_res = _check_python()
    deps_res = _check_dependencies()
    temp_res = _check_temp_dir(config)
    healthy = python_res.ok and deps_res.ok and temp_res.ok
    return DoctorReport(
        status="ok" if healthy else "error",
        exit_code=0 if healthy else 1,
        python=python_res,
        dependencies=deps_res,
        temp_dir=temp_res,
    )
