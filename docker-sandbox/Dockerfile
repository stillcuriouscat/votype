# Test sandbox image: minimal Python + pytest, run as a non-root user.
# Nothing from the host home directory is ever copied in.
FROM python:3.12-slim

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin sandbox

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

USER sandbox
WORKDIR /workspace
CMD ["python", "-m", "pytest"]
