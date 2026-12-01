FROM python:3.13-slim-trixie

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential gir1.2-glib-2.0 git libcairo2-dev libgirepository-2.0-dev libsystemd-dev pkg-config \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home ct

COPY pyproject.toml README.md LICENSE requirements-integration.txt /tmp/wmbc/
COPY wmbc /tmp/wmbc/wmbc
RUN pip install --no-cache-dir -r /tmp/wmbc/requirements-integration.txt /tmp/wmbc \
    "cthingsco-smpclient[wirepas] @ git+https://github.com/cthings-co/smpclient.git@998513e65caa44932c9f77d16b30c5e206c7e749" \
    "cthingsco-smpmgr @ git+https://github.com/cthings-co/smpmgr.git@233ae9a14b132929450ead25ec542b7a1b279281" \
    && pip check && rm -rf /tmp/wmbc
COPY docker/image/fota.py /home/ct/fota.py
USER ct
CMD ["python3", "-m", "wmbc", "--help"]
