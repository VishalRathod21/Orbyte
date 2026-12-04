"""Nexus AI backend."""

import os as _os

__version__ = "0.1.0"

# ONNX Runtime (imported by FastEmbed, which qdrant-client imports in every process that talks to
# Qdrant) sends usage telemetry to Microsoft by default: the G2.6 review observed TLS connections
# to its collector from a container. Nexus must make no outbound call it does not intend, so it is
# switched off before ONNX Runtime can be imported. The image sets the same default
# (deploy/docker/backend.Dockerfile); an explicit value in the environment is respected.
_os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
