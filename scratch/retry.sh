#!/bin/zsh
# retry N CMD...: run CMD up to N times, sleeping 1s between attempts.
retry() {
  local n=$1; shift
  local i=0
  while (( i < n )); do
    "$@" && return 0
    i=$((i+1))
    sleep 1
  done
  return 1
}
