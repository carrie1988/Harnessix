# Harbor 完整产品验收用的离线夹具镜像：安装真实的产品 Wheel、写入指向本地 HTTPS SSE 假 Provider 的产品配置，
# 容器启动时先在后台运行假 Provider，再执行 Harbor 给出的命令。不调用真实模型。
# 由 `integrations/harbor/fixtures/prepare_image.py` 准备构建目录（锁定依赖的 `requirements.txt`、`wheels/` 下的产品 Wheel）
# 并构建；用法见 `docs/operations/evaluation-integrations.md` 第 6 节。
# 默认锁定多架构索引；无法访问Docker Hub的主机以构建参数传入已核对ID的本地标签。
ARG BASE_IMAGE=python@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159
FROM ${BASE_IMAGE}
# pip依赖带哈希校验，可经镜像源安装而不影响内容。
# `PIP_INDEX_URL` 构建参数：pip 的包索引地址，默认 PyPI。
ARG PIP_INDEX_URL=https://pypi.org/simple
# 安装 git 命令行工具；安装后删除 apt 索引，不把它留在镜像层里。
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
# 安装由产品 `uv.lock` 导出的锁定依赖，每个包都按哈希校验。
COPY requirements.txt /fixture/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /fixture/requirements.txt
# 安装构建目录中的产品 Wheel；依赖已在上一步装好，`--no-deps` 不再解析依赖。
COPY wheels/ /fixture/wheels/
RUN pip install --no-deps /fixture/wheels/harnessix-*.whl
# `provider.py`：本地 OpenAI SSE 假 Provider；`configure.py`：生成产品配置；`entrypoint.sh`：容器入口。
COPY provider.py configure.py entrypoint.sh /fixture/
# 生成只用于本夹具的自签名证书（`127.0.0.1` 与 `localhost`，有效期 3650 天），供假 Provider 提供 HTTPS；
# 把证书追加到镜像内 `certifi` 的信任列表，产品仍按 HTTPS 校验证书。宿主机的信任库不受影响。
RUN apt-get update && apt-get install -y --no-install-recommends openssl && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /opt/harnessix \
    && openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj '/CN=Harnessix Local Fixture' \
       -addext 'subjectAltName=IP:127.0.0.1,DNS:localhost' \
       -keyout /opt/harnessix/fixture.key -out /opt/harnessix/fixture.crt \
    && python -c "import certifi; open(certifi.where(), 'ab').write(open('/opt/harnessix/fixture.crt', 'rb').read())"
# 生成产品配置 `/opt/harnessix/product.json`；写入任务要读取的 `/app/exercise.txt`（只读 review 任务的答案来源）。
RUN mkdir -p /app /opt/harnessix && python /fixture/configure.py && chmod 755 /fixture/entrypoint.sh && printf 'value=42\n' > /app/exercise.txt
# 产品配置中 Secret 引用指向的环境变量；值是只对本地假 Provider 有效的固定字符串，不是真实凭据。
ENV HARNESSIX_FIXTURE_API_KEY=fixture-local-only
# 入口脚本在后台启动假 Provider，再用 `exec` 执行 Harbor 传入的命令。
ENTRYPOINT ["/fixture/entrypoint.sh"]
WORKDIR /app
