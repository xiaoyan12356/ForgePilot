# syntax=docker/dockerfile:1.7
#
# 基础镜像以 digest 唯一确定，禁止使用浮动 tag（design §5.6 供应链约束）。
# digest 对应 python:3.12-slim-bookworm 的多架构索引；
# 两条 FROM 必须使用同一 digest，由 tests/test_bootstrap.py 断言。
#
# 重新生成 digest：
#   curl -s -H "Authorization: Bearer $(curl -s 'https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/python:pull' | jq -r .token)" \
#        -H "Accept: application/vnd.oci.image.index.v1+json" \
#        -D- -o /dev/null https://registry-1.docker.io/v2/library/python/manifests/3.12-slim-bookworm | grep -i docker-content-digest

FROM python@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

COPY requirements.lock ./
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --require-hashes -r requirements.lock

COPY pyproject.toml ./
COPY src ./src
RUN /opt/venv/bin/pip install --no-deps .


FROM python@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS runtime

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

RUN groupadd --system forgepilot \
 && useradd --system --gid forgepilot --home /app --shell /usr/sbin/nologin forgepilot

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /build/src /app/src

USER forgepilot

EXPOSE 8000

# 应用入口 forgepilot.api.app:app 由 Task 12「工单与任务查询接口族」创建 FastAPI 实例。
# 在该模块落地前，本镜像仅用于构建校验与依赖审计，不可作为服务运行。
CMD ["uvicorn", "forgepilot.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
