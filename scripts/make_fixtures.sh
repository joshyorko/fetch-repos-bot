#!/usr/bin/env bash
# Create offline fixture git repos of uneven size plus seed payloads for them.
#   scripts/make_fixtures.sh <dir> [count]
# Writes <dir>/repos/repo-NN and <dir>/seed-{good,mixed,empty}.json.
set -euo pipefail
DIR="$(mkdir -p "$1" && cd "$1" && pwd)"
COUNT="${2:-9}"
export GIT_AUTHOR_NAME=fixture GIT_AUTHOR_EMAIL=fixture@example.invalid
export GIT_COMMITTER_NAME=fixture GIT_COMMITTER_EMAIL=fixture@example.invalid
mkdir -p "$DIR/repos"
for n in $(seq 1 "$COUNT"); do
  i="$(printf '%02d' "$n")"
  repo="$DIR/repos/repo-$i"
  [[ -d "$repo/.git" ]] && continue
  git init -q -b main "$repo"
  # Uneven work: every third repo carries ~2-5 MB of incompressible data.
  if (( n % 3 == 0 )); then
    head -c $(( (n % 4 + 2) * 1024 * 1024 )) /dev/urandom > "$repo/blob.bin"
  fi
  for f in $(seq 1 $(( n * 3 ))); do echo "file $f of repo $i" > "$repo/f$f.txt"; done
  git -C "$repo" add -A && git -C "$repo" commit -q -m "fixture repo $i"
done
python3 -I - "$DIR" "$COUNT" <<'PY'
import json, sys
from pathlib import Path
root, count = Path(sys.argv[1]), int(sys.argv[2])
good = [{"Name": f"repo-{i:02d}", "URL": f"file://{root}/repos/repo-{i:02d}"} for i in range(1, count + 1)]
(root / "seed-good.json").write_text(json.dumps({"org": "fixture", "repos": good}, indent=2))
mixed = good + [
    {"Name": "no-such-repo", "URL": f"file://{root}/repos/does-not-exist"},        # GIT_ERROR (business)
    {"Name": "unreachable", "URL": "https://127.0.0.1:9/fixture/unreachable.git"},  # NETWORK_ERROR + token redaction
    {"Name": "missing-url"},                                                       # rejected MISSING_URL
    "not-an-object",                                                               # rejected MALFORMED_ROW
    {"Name": "repo-01", "URL": f"file://{root}/repos/repo-01"},                    # rejected DUPLICATE_IDENTITY
]
(root / "seed-mixed.json").write_text(json.dumps({"org": "fixture", "repos": mixed}, indent=2))
(root / "seed-empty.json").write_text(json.dumps({"org": "fixture", "repos": []}, indent=2))
PY
echo "$DIR"
