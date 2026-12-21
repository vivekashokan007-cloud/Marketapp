#!/usr/bin/env bash
# R6 low-heap harness: SYNTHETIC data, real migrator classes, -Xmx32m. Usage: run.sh <workdir> [budget_ms]
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"; repo="$(cd "$here/../.." && pwd)"
work="$1"; budget="${2:-8000}"
classes="$repo/app/build/tmp/kotlin-classes/debug"
stdlib="$(find "${GRADLE_USER_HOME:-$HOME/.gradle}/caches" -name 'kotlin-stdlib-[0-9]*.jar' ! -name '*sources*' | sort -V | tail -1)"
mkdir -p "$work/out"
javac -d "$work/out" -cp "$classes:$stdlib" "$here/LowHeapHarness.java"
java -Xmx32m -cp "$work/out:$classes:$stdlib" LowHeapHarness "$work/data" "$work/journal" "$budget"
