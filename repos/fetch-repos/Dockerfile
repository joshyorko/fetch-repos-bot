# Base on the official GitHub Actions Runner image
FROM ghcr.io/actions/actions-runner:latest
# Switch to root for installations
USER root

# Install rcc (Robocorp Command Center)
# v18.20.1+ is required for the schema-v1 provider shorthand in conda.yaml
ARG RCC_VERSION=v18.20.2
ARG RCC_SHA256=93d9d5db8a389b3bf98038c532d2445bffe3c283cd7b3ef6b9483574d964c72d
RUN curl -fsSL -o rcc https://github.com/joshyorko/rcc/releases/download/${RCC_VERSION}/rcc-linux64 \
 && echo "${RCC_SHA256}  rcc" | sha256sum -c - \
 && chmod a+x rcc \
 && mv rcc /usr/local/bin/

# Copy configuration and values for fetch-repos
# These files are copied to repos/ by the GitHub Action before building
COPY conda.yaml /workspace/conda.yaml
COPY robot.yaml /workspace/robot.yaml

WORKDIR /workspace

# Switch to runner user and set up holotree environment
USER runner
RUN rcc config identity -t
RUN rcc holotree vars

# The holotree environment is now created and available in the runner's home directory
