# Use a base image with common development tools
FROM debian:trixie-slim

# Ensure all packages are updated to the latest security patches
# RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*

# Install essential build tools and dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    ccache \
    git \
    libssl-dev \
    libelf-dev \
    fakeroot \
    ca-certificates \
    python3-pip \
    python3-dev \
    patch \
    bc \
    ripgrep \
    rsync \
    && rm -rf /var/lib/apt/lists/*

RUN apt-get update && apt-get install -y --no-install-recommends \
    wget \
    gnupg \
    lsb-release \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN apt-get update && apt-get install -y --no-install-recommends \
    clang \
    llvm \
    lld \
    && rm -rf /var/lib/apt/lists/*

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3-full \
    && rm -rf /var/lib/apt/lists/*

RUN apt-get update && apt-get install -y --no-install-recommends \
    flex \
    bison \
    pkg-config \
    && rm -rf /var/lib/apt/lists/*


# Set up a non-root user and a read-only user for subagents.
# Make /home/patchwise traversable so patchwise-ro can reach kernel/ and .venv/.
RUN useradd -m -s /bin/bash patchwise && \
    chmod 755 /home/patchwise && \
    useradd -M -r -s /bin/bash patchwise-ro

# Set the working directory
WORKDIR /home/patchwise

# Set up the build directory
RUN mkdir /home/patchwise/build && chown -R patchwise:patchwise /home/patchwise/build

# Set up Python virtual environment
RUN python3 -m venv /home/patchwise/.venv
ENV PATH="/home/patchwise/.venv/bin:$PATH"
ENV PATH="/usr/lib/ccache:$PATH"
# Stop read-only git commands (status, diff) from taking optional .git/index.lock
# locks so concurrent read-only execs do not collide; real git writes still lock.
ENV CCACHE_DIR="/home/patchwise/build/.ccache" \
    CCACHE_MAXSIZE="40G" \
    CCACHE_COMPILERCHECK="content" \
    GIT_OPTIONAL_LOCKS="0"

USER patchwise
