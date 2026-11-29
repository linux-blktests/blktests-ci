# SPDX-License-Identifier: GPL-2.0-or-later
FROM python:3.13-slim-bookworm
WORKDIR /app
COPY server.py client.py /app/
RUN chmod 0644 /app/*.py
USER 1001:1001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python3", "/app/server.py"]
