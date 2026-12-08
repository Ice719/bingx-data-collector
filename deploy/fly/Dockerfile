# 收集器只用標準庫；image 只放執行環境，程式碼在 volume 上的 git clone（git pull 即更新）。
FROM python:3.14-slim
RUN apt-get update && apt-get install -y --no-install-recommends git openssh-client ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
ENV TZ=UTC PYTHONUNBUFFERED=1
COPY deploy/fly/sched.py deploy/fly/run.sh deploy/fly/entrypoint.sh /app/
RUN chmod +x /app/*.sh
ENTRYPOINT ["/app/entrypoint.sh"]
