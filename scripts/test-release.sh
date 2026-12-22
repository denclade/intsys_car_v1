#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Dennis Burgermeister
# SPDX-License-Identifier: GPL-3.0-or-later

# Checks scripts/release.sh without network: what prepare refuses, commits and
# tags, what verify accepts, and what publish sends to a made-up Forgejo. The
# same file in every intsys repository.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
scripts="$PWD/scripts"
scratch="$(mktemp -d)"
server=""
trap '[[ -z $server ]] || kill "$server" 2>/dev/null; rm -rf -- "$scratch"' EXIT
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@invalid GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@invalid

failures=0
fail() {
    echo "FAIL $*"
    failures=$((failures + 1))
}
# expect TEXT COMMAND...: succeeds and says TEXT. refuse: the same for a failure.
expect() {
    local text="$1" said
    shift
    said="$("$@" 2>&1)" || fail "$* failed: $said"
    [[ $said == *"$text"* ]] || fail "$* lacks '$text': $said"
}
refuse() {
    local text="$1" said
    shift
    if said="$("$@" 2>&1)"; then fail "$* was accepted, expected: $text"; fi
    [[ $said == *"$text"* ]] || fail "$* lacks '$text': $said"
}

# This repository's own release.conf fits its version file.
expect " -> " ./scripts/release.sh prepare major --dry-run

repo="$scratch/repo"
mkdir -p "$repo/scripts"
cp "$scripts/release.sh" "$repo/scripts/"
cat >"$repo/scripts/release.conf" <<'CONF'
APP="demo"
BRANCH="main"
VERSION_FILE="package.json"
VERSION_LINE='^(  "version": ")([^"]*)(",?)$'
SYNC='[ ! -e fail-sync ] && sed -n "s/^  \"version\": //p" package.json >lock'
SYNC_FILE="lock"
CHECK='[ ! -e .git/fail-check ]'
CONF
printf '{\n  "name": "demo",\n  "version": "1.0.9",\n  "other": {"version": "1.0.9"}\n}\n' >"$repo/package.json"
echo '"1.0.9",' >"$repo/lock"
cd "$repo"
git init -q -b main
git remote add origin git@git.home.example:demo
git add -A
git commit -qm initial
release=./scripts/release.sh

refuse "give the version" $release prepare
refuse "neither patch, minor, major nor X.Y.Z" $release prepare path
refuse "is lower than" $release prepare 1.0.8
expect "1.0.9 -> 1.1.0 (v1.1.0)" $release prepare minor --dry-run
touch untracked
refuse "not clean" $release prepare patch
rm untracked
git switch -qc side
refuse "on main" $release prepare patch
git switch -q main
touch .git/fail-check
refuse "the checks failed" $release prepare patch
rm .git/fail-check
git checkout -q -- .
[[ -z $(git tag) && $(git rev-list --count HEAD) == 1 ]] || fail "a refused prepare committed or tagged"

expect "No remote on git.dencla.de yet" $release prepare 1.0.9
[[ $(git rev-list --count HEAD) == 1 && $(git tag) == v1.0.9 ]] || fail "the untagged current version needs a tag, not a commit"
refuse "exists already" $release prepare 1.0.9
git remote add web https://git.dencla.de/intsys/demo.git
git remote add public ssh://git.dencla.de/intsys/demo.git
expect "git push public main v1.0.10" $release prepare patch
[[ $(git show HEAD:package.json | grep -c '1\.0\.10') == 1 && $(git show HEAD:lock) == '"1.0.10",' ]] || fail "version or lock file wrong"
[[ $(git log -1 --format=%s) == "(c) Version 1.0.10" && $(git cat-file -t v1.0.10) == tag && -z $(git status --porcelain) ]] || fail "commit or tag wrong"

expect "ok: v1.0.10" $release verify v1.0.10
refuse "does not match the version" $release verify v1.0.9
git commit -q --allow-empty -m '(+) "Neues" für alle'
refuse "not on the checked-out commit" $release verify v1.0.10
$release prepare minor >/dev/null

# --- publish ------------------------------------------------------------------

cat >"$scratch/forgejo.py" <<'PY'
import json, re, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
state = {"release": None, "assets": [], "last": 10}
class Forgejo(BaseHTTPRequestHandler):
    def reply(self, status, body=None):
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    def handle_request(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        base = "/api/v1/repos/intsys/demo/releases"
        if self.path == "/state": return self.reply(200, state)
        if self.path == "/drop":
            state["assets"] = state["assets"][:1]; return self.reply(200)
        if self.headers.get("Authorization") != "token secret": return self.reply(401)
        if self.path == base + "/tags/v1.1.0":
            return self.reply(200, {**state["release"], "assets": state["assets"]}) if state["release"] else self.reply(404)
        if self.command == "POST" and self.path == base:
            state["release"] = {"id": 7, **json.loads(body)}
            return self.reply(201, {**state["release"], "assets": []})
        match = re.fullmatch(base + r"/7/assets/(\d+)", self.path)
        if self.command == "DELETE" and match:
            state["assets"] = [a for a in state["assets"] if a["id"] != int(match[1])]; return self.reply(204)
        match = re.fullmatch(base + r"/7/assets\?name=(.+)", self.path)
        if self.command == "POST" and match:
            state["last"] += 1; state["assets"].append({"id": state["last"], "name": match[1]}); return self.reply(201, {})
        self.reply(500)
    do_GET = do_POST = do_DELETE = handle_request
    def log_message(self, *args): pass
server = HTTPServer(("127.0.0.1", 0), Forgejo)
open(sys.argv[1], "w").write(str(server.server_port) + "\n")
server.serve_forever()
PY
python3 "$scratch/forgejo.py" "$scratch/port" &
server=$!
for _ in $(seq 1 50); do [[ -s $scratch/port ]] && break; sleep 0.1; done
base="http://127.0.0.1:$(cat "$scratch/port")"
export FORGEJO_TOKEN=secret FORGEJO_API="$base/api/v1" FORGEJO_REPOSITORY=intsys/demo
state() { curl -s "$base/state" | python3 -c "import json, sys; s = json.load(sys.stdin); print($1)"; }

mkdir "$scratch/dist"
echo app >"$scratch/dist/demo.tar.gz"
refuse "is missing" $release publish v1.1.0 "$scratch/dist/none"
refuse "no release tag" $release publish probe
expect "attached SHA256SUMS" $release publish v1.1.0 "$scratch/dist/demo.tar.gz"
[[ $(state 's["release"]["body"]') == '- (+) "Neues" für alle' ]] || fail "notes: $(state 's["release"]["body"]')"
expect "is complete" $release publish v1.1.0 "$scratch/dist/demo.tar.gz"
curl -s "$base/drop"
expect "attached demo.tar.gz" $release publish v1.1.0 "$scratch/dist/demo.tar.gz"
[[ $(state '[a["name"] for a in s["assets"]]') == "['demo.tar.gz', 'SHA256SUMS']" ]] || fail "a broken upload is not replaced"
expect "is complete" $release publish v1.1.0

[[ $failures == 0 ]] || { echo "$failures release check(s) failed"; exit 1; }
echo "ok: release checks"
