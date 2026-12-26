FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
WORKDIR /app
COPY cli.tar.gz /tmp/cli.tar.gz
RUN echo "6c65703940d05be35561b9e007cfe8a01e26208f7d2a6c158695eb5a4a8e8615  /tmp/cli.tar.gz" | sha256sum -c - \
 && tar -xzf /tmp/cli.tar.gz --strip-components=1 -C /usr/local/bin pachctl_2.12.2_linux_arm64/pachctl \
 && rm /tmp/cli.tar.gz
COPY pach_harness/*.py /app/pach_harness/
USER 1000:1000
CMD ["python3","-B","-S","-m","pach_harness.console_pod"]
