#!/bin/bash
# Writes gammatrade/services/messages_pb2.py and .pyi. Needs: pip install grpcio-tools
set -e
cd "$(dirname "$0")/.."
python -m grpc_tools.protoc -I proto --python_out=gammatrade/services --pyi_out=gammatrade/services gammatrade.proto
for end in py pyi; do mv "gammatrade/services/gammatrade_pb2.$end" "gammatrade/services/messages_pb2.$end"; done
