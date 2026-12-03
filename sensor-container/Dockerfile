# Sensor image: runs collect-sensors (sensor-container/collector) as PID 1.
# Built from the repository root:
#     docker build -f sensor-container/Dockerfile -t "$SENSOR_IMAGE" .
# Run privileged with --gpus all; NVML comes from the NVIDIA Container Toolkit.

# Base image: the tag is for readability; the digest is what is actually used.
ARG UBUNTU_IMAGE_DIGEST=sha256:261d8cb462e9e7dba34577fd5e443220b1d9cc650157958bbab4523a5c5124e2

# Ubuntu packages come from a dated archive snapshot, so every rebuild resolves
# the same versions; the build fails if the snapshot does not provide exactly
# this python3.
ARG UBUNTU_SNAPSHOT=20261202T000000Z
ARG PYTHON3_VERSION=3.12.3-0ubuntu2.1

# --- build: turbostat and the Python venv -----------------------------------------
FROM ubuntu:24.04@${UBUNTU_IMAGE_DIGEST} AS build

ARG DEBIAN_FRONTEND=noninteractive
ARG UBUNTU_SNAPSHOT
ARG PYTHON3_VERSION
# turbostat is built from this kernel.org tarball. 7.0.14 carries turbostat
# 2026.02.14, the version whose pipe flushing and Bzy_MHz weighting were
# checked on workstation1; the build fails if the source reports another.
ARG KERNEL_VERSION=7.0.14
ARG KERNEL_SHA256=de9999b784d2293f00d39c62d8f92a08ab8a54bc4e80ffd250a0c09cb07a0f98
ARG TURBOSTAT_VERSION=2026.02.14

# The snapshot archive is HTTPS-only and the base image has no CA bundle, so
# ca-certificates comes from the live archive first. It only provides TLS
# trust for downloads that are verified anyway (apt signatures, the kernel
# SHA-256 and pip hashes); every package that builds or runs the collector
# comes from the snapshot.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates; \
    printf 'APT::Snapshot "%s";\n' "${UBUNTU_SNAPSHOT}" > /etc/apt/apt.conf.d/50sensor-snapshot; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        curl xz-utils gcc make libc6-dev libcap-dev \
        "python3=${PYTHON3_VERSION}" "python3-venv=${PYTHON3_VERSION}"; \
    rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    cd /tmp; \
    curl -fsSL -o linux.tar.xz \
        "https://cdn.kernel.org/pub/linux/kernel/v${KERNEL_VERSION%%.*}.x/linux-${KERNEL_VERSION}.tar.xz"; \
    echo "${KERNEL_SHA256}  linux.tar.xz" | sha256sum -c -; \
    tar -xJf linux.tar.xz \
        "linux-${KERNEL_VERSION}/tools" \
        "linux-${KERNEL_VERSION}/arch/x86/include" \
        "linux-${KERNEL_VERSION}/include"; \
    make -C "linux-${KERNEL_VERSION}/tools/power/x86/turbostat"; \
    install -m 0755 "linux-${KERNEL_VERSION}/tools/power/x86/turbostat/turbostat" /usr/local/bin/turbostat; \
    /usr/local/bin/turbostat --version 2>&1 | grep -F "turbostat version ${TURBOSTAT_VERSION} "; \
    rm -rf /tmp/linux.tar.xz "/tmp/linux-${KERNEL_VERSION}"

# nvidia-ml-py is the only Python dependency; pip checks the exact version and
# hash. pip itself is removed afterwards, since nothing installs at runtime.
COPY sensor-container/requirements.txt /tmp/requirements.txt
RUN set -eux; \
    python3 -m venv /opt/venv; \
    /opt/venv/bin/python -m pip install --no-cache-dir --disable-pip-version-check \
        --require-hashes --only-binary=:all: -r /tmp/requirements.txt; \
    /opt/venv/bin/python -m pip uninstall -y pip; \
    rm /tmp/requirements.txt

# --- runtime -------------------------------------------------------------------------
FROM ubuntu:24.04@${UBUNTU_IMAGE_DIGEST}

ARG DEBIAN_FRONTEND=noninteractive
ARG UBUNTU_SNAPSHOT
ARG PYTHON3_VERSION

# Every runtime package comes from the snapshot. The build stage's CA bundle
# is used only for this apt run and is not left in the image. kmod provides
# /sbin/modprobe, which turbostat runs to load msr (/lib/modules is mounted
# read-only at run time); libcap2 is turbostat's only extra library.
COPY --from=build /etc/ssl/certs/ca-certificates.crt /tmp/apt-ca.crt
RUN set -eux; \
    printf 'APT::Snapshot "%s";\n' "${UBUNTU_SNAPSHOT}" > /etc/apt/apt.conf.d/50sensor-snapshot; \
    apt-get -o Acquire::https::CaInfo=/tmp/apt-ca.crt update; \
    apt-get -o Acquire::https::CaInfo=/tmp/apt-ca.crt install -y --no-install-recommends \
        "python3=${PYTHON3_VERSION}" kmod libcap2; \
    rm -rf /var/lib/apt/lists/* /tmp/apt-ca.crt

COPY --from=build /usr/local/bin/turbostat /usr/local/bin/turbostat
COPY --from=build /opt/venv /opt/venv

# NVML only: the toolkit injects the driver's utility libraries (libnvidia-ml).
ENV NVIDIA_DRIVER_CAPABILITIES=utility
ENV PYTHONPATH=/opt

# The collector comes last so editing it does not rebuild the layers above.
# collect-sensors execs Python, so the collector is PID 1 and receives
# docker stop's SIGTERM directly.
COPY sensor-container/collector/ /opt/collector/
COPY sensor-container/collect-sensors /usr/local/bin/collect-sensors
RUN set -eux; \
    chmod 0755 /usr/local/bin/collect-sensors; \
    test "$(command -v collect-sensors)" = /usr/local/bin/collect-sensors; \
    collect-sensors --help > /dev/null; \
    /opt/venv/bin/python -c 'import pynvml, collector.collector'; \
    turbostat --version 2>&1 | grep -F 'turbostat version'; \
    command -v modprobe

CMD ["collect-sensors", "--help"]
