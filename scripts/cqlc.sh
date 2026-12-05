#!/usr/bin/env bash
# CQL -> ELM using the translator jars from the pinned br-payer image (no separate download).
# Usage: scripts/cqlc.sh <outDir> <file.cql|dir|--fhirhelpers> ...
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CACHE="$ROOT/.cache/cqlc"
IMAGE="$(sed -n 's/^ *image: \(hlseven\/davinci-br-payer@sha256:[0-9a-f]*\).*/\1/p' "$ROOT/docker-compose.yml")"
if [ ! -d "$CACHE/lib" ]; then
  mkdir -p "$CACHE/war"
  cid="$(docker create "$IMAGE")"
  trap 'docker rm -f "$cid" >/dev/null' EXIT
  docker cp "$cid:/app/main.war" "$CACHE/main.war"
  (cd "$CACHE/war" && unzip -oq ../main.war 'WEB-INF/lib/*' 'WEB-INF/classes/library/common/*')
  mv "$CACHE/war/WEB-INF/lib" "$CACHE/lib"
  mv "$CACHE/war/WEB-INF/classes/library/common" "$CACHE/payer-common"
  rm -rf "$CACHE/war" "$CACHE/main.war"
fi
SRC="$ROOT/infra/payer/cqlc/CqlCompile.java"
if [ ! -f "$CACHE/classes/CqlCompile.class" ] || [ "$SRC" -nt "$CACHE/classes/CqlCompile.class" ]; then
  mkdir -p "$CACHE/classes"
  javac -nowarn -cp "$CACHE/lib/*" -d "$CACHE/classes" "$SRC"
fi
exec java -cp "$CACHE/lib/*:$CACHE/classes" CqlCompile "$@"
