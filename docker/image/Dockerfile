FROM python:3.13-slim-trixie

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential gir1.2-glib-2.0 git libcairo2-dev libgirepository-2.0-dev libsystemd-dev pkg-config \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home ct

COPY pyproject.toml README.md LICENSE requirements-integration.txt /tmp/wmbc/
COPY wmbc /tmp/wmbc/wmbc
RUN pip install --no-cache-dir -r /tmp/wmbc/requirements-integration.txt /tmp/wmbc \
    "cthingsco-smpclient[wirepas]>=7.5.1,<8" \
    "cthingsco-smpmgr>=0.20.3,<0.21" \
    && pip check && rm -rf /tmp/wmbc
COPY docker/image/fota.py /home/ct/fota.py
USER ct
CMD ["python3", "-m", "wmbc", "--help"]
