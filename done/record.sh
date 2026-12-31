#!/usr/bin/env bash
# Prepare the record only when the checked-out commit holds exactly the content the record names.
if [ -z "$CI_RULES_RECORD" ]; then
  exit 0
fi
checkout=(git -C "$GITHUB_WORKSPACE" -c safe.directory='*')
tree=$("${checkout[@]}" rev-parse --verify --quiet 'HEAD^{tree}')
if ! "${checkout[@]}" diff --quiet HEAD -- 2>/dev/null; then
  tree=""
fi
case "$CI_RULES_RECORD" in
  "ci-rules-passed-${tree:-none}-"*) ;;
  *)
    echo "ci-rules: the tested checkout is not the content of this event; no record is left."
    exit 0
    ;;
esac
file="$RUNNER_TEMP/ci-rules-passed.txt"
if echo passed > "$file"; then
  echo "file=$file" >> "$GITHUB_OUTPUT"
fi
exit 0
