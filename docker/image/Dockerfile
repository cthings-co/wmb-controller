FROM python:3.13-alpine3.21

RUN adduser --disabled-password ct

RUN apk add --no-cache \
		build-base \
		bash \
		dpkg \
		elogind-dev \
		cairo-dev \
		gobject-introspection-dev \
		git

# TODO: install from PyPi after mainlining Wirepas changes
RUN git clone https://github.com/cthings-co/smpclient.git --branch wmbc && cd smpclient && pip3 install .
RUN git clone https://github.com/cthings-co/smpmgr.git --branch wmbc && cd smpmgr && pip3 install .
RUN wget https://raw.githubusercontent.com/cthings-co/wmb-controller/refs/tags/v1.0.4/scripts/fota.py
RUN chown ct:ct fota.py && mv fota.py /home/ct
COPY pyproject.toml README.md LICENSE /tmp/wmbc/
COPY wmbc /tmp/wmbc/wmbc
RUN pip3 install pygobject==3.50 /tmp/wmbc && rm -rf /tmp/wmbc
USER ct

CMD ["python3", "-m", "wmbc", "--help"]
