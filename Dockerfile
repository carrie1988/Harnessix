# 从当前源码树构建一个只包含 Harnessix 产品命令行的容器镜像（仓库根目录执行 `docker build .`）。
# 镜像以非 root 用户运行 `harnessix` 命令，不监听任何端口；不带参数启动时打印 `harnessix --help`。
# 发布流程只在 GitHub Release 中附上 Wheel，不构建也不推送这个镜像（见 `docs/operations/release.md`）。
# 构建上下文的排除规则见 `.dockerignore`。

# 基础镜像：官方 Python 3.14 精简版，与 `pyproject.toml` 的 `requires-python` 下限一致。标签未固定摘要。
FROM python:3.14-slim

# PYTHONDONTWRITEBYTECODE=1：运行时不写 `.pyc` 文件；PYTHONUNBUFFERED=1：标准输出与标准错误不缓冲，
# 日志立即出现在 `docker logs` 中。
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Git 用来安装 AgentWeft，Agent 处理仓库时也需要。
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
# 创建固定 UID 10001 的普通用户 `harnessix` 及其主目录（产品默认把配置与状态放在 `~/.harnessix`）。
RUN useradd --create-home --uid 10001 harnessix
WORKDIR /app
# 复制构建 Wheel 需要的元数据文件：`README.md` 是 `pyproject.toml` 的 `readme`，`LICENSE` 是 `license-files`。
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# 用 pip 从源码安装产品；`--no-cache-dir` 不把下载缓存留在镜像层里。
# pip 按 `pyproject.toml` 的版本范围解析依赖，不读取上一步复制的 `uv.lock`。
RUN pip install --no-cache-dir .

# 此后的指令和容器内启动的进程都以普通用户 `harnessix` 运行，不使用 root。
USER harnessix
# 容器的入口固定为 `harnessix` 命令；`docker run <镜像> <子命令> ...` 的参数直接传给它。
ENTRYPOINT ["harnessix"]
# 没有给出参数时的默认参数：打印帮助后退出。
CMD ["--help"]
