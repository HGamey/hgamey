#!/bin/bash
# 干净环境部署冒烟：照 README「部署」「接入外部 agent」一节，从 clone 出来的仓库开始，
# 部署一个中心、登记一个 agent、跑一个不需要手机的作业，并打开网页看板。
# 这是 README 的可执行版本：README 的步骤变了、或者和实际不一致时，这里会变红。
#
# 用法（在仓库根目录，已装好 README「前置条件」里的东西）：
#   deploy/ci/clean-deploy-smoke.sh [工作目录]
# 环境变量：SMOKE_PORT（默认 38765）、SMOKE_EXPERIMENT_REF（默认 main）、SMOKE_NO_BUILD（调试用）
# 不碰任何真实节点、手机或凭据：口令、token 都在工作目录里现生成。
set -euo pipefail

REPO=$(cd "$(dirname "$0")/../.." && pwd)
WORK=${1:-$(mktemp -d)}
PORT=${SMOKE_PORT:-38765}
EXPERIMENT_REF=${SMOKE_EXPERIMENT_REF:-main}
ROOT=$WORK/node
# 工具链留在原来的位置，其余（口令、token、锁目录）都放进工作目录里的新 HOME。
export CARGO_HOME=${CARGO_HOME:-$HOME/.cargo} RUSTUP_HOME=${RUSTUP_HOME:-$HOME/.rustup}
export PATH="$CARGO_HOME/bin:$PATH"
export HOME=$WORK/home
export HG_CONFIG_DIR=$HOME/.config/hgamey
export DEVLOCK_DIR=$HOME/.local/state/phonefarm/locks
URL=http://127.0.0.1:$PORT
step() { printf '\n== %s\n' "$*"; }
fail() { printf '::error::%s\n' "$*"; exit 1; }

mkdir -p "$HOME" "$ROOT/.state"
# 新 HOME 里没有 git 配置：CI 里检出目录的属主和运行用户可能不同（dubious ownership），在这里信任一次。
git config --global --add safe.directory "$REPO"
mkdir -p "$DEVLOCK_DIR" "$HG_CONFIG_DIR"
chmod 700 "$HG_CONFIG_DIR"

step "0. 前置条件（README「部署」→「前置条件」）"
for tool in python3 cargo git zsh cc; do
  command -v "$tool" >/dev/null || fail "缺少 $tool：README 前置条件应已列出它"
done
python3 -c 'import sys; assert sys.version_info >= (3, 12), sys.version'

step "1. 管理 token、网页口令、启动配置（README「准备节点本地配置」）"
python3 -c 'import secrets; print(secrets.token_hex(32))' > "$ROOT/.state/node.token"
chmod 600 "$ROOT/.state/node.token"
for f in dash steer; do python3 -c 'import secrets; print(secrets.token_urlsafe(18))' > "$HG_CONFIG_DIR/$f.pass"; done
chmod 600 "$HG_CONFIG_DIR"/*.pass
cat > "$ROOT/node-launch.json" <<JSON
{"schema": "hgamey/node-launch@1", "node_token_file": "$ROOT/.state/node.token",
 "service_args": ["--port", "$PORT", "--host", "127.0.0.1", "--data-dir", "$ROOT/data",
                  "--phonefarm", "$ROOT/phonefarm", "--game-opt-loop", "$ROOT/game_opt_loop"]}
JSON

step "2. 服务：容器和 CI 没有 systemd，用一个 start/stop 小脚本代替（README「前置条件」第二条）"
cat > "$WORK/svc.sh" <<SVC
#!/bin/bash
export HOME=$HOME HG_CONFIG_DIR=$HG_CONFIG_DIR DEVLOCK_DIR=$DEVLOCK_DIR PATH="$PATH"
PIDFILE=$ROOT/.svc.pid
case "\$1" in
  start) nohup setsid "$ROOT/harness-ops/node/run_node.sh" --config "$ROOT/node-launch.json" --workdir "$ROOT" --no-tunnel \\
           > "$ROOT/run_node.log" 2>&1 < /dev/null &
         echo \$! > "\$PIDFILE" ;;
  stop)  if [ -f "\$PIDFILE" ]; then kill -- -"\$(cat "\$PIDFILE")" 2>/dev/null || true; rm -f "\$PIDFILE"; fi
         pkill -f "$ROOT/.*node_service.py" 2>/dev/null || true ;;
esac
SVC
chmod +x "$WORK/svc.sh"
cat > "$ROOT/deploy-node.json" <<JSON
{"schema": "hgamey/deploy-node@1", "name": "smoke", "root": "$ROOT", "work": "$ROOT/.deploy",
 "jobs_roots": ["$ROOT/data/jobs"],
 "stop": [["$WORK/svc.sh", "stop"]], "start": [["$WORK/svc.sh", "start"]],
 "nodes": [{"url": "$URL", "token_file": "$ROOT/.state/node.token"}],
 "gray_layer": false, "path_prepend": ["$CARGO_HOME/bin"]}
JSON

step "3. 部署并核对（README「部署与核对」）"
# 故意不设 no_proxy：环境里有 http_proxy 时，本机节点也必须能部署。
cd "$REPO"
COMMIT=$(git rev-parse HEAD)   # 部署被检出的这个提交（PR 就是 PR 的合并提交），不是 origin/main
python3 deploy.py --config "$ROOT/deploy-node.json" --ref "$COMMIT" | tee "$WORK/deploy.json"
python3 - "$WORK/deploy.json" <<'PY' || { tail -30 "$ROOT/node_service.log" 2>/dev/null; fail "部署回执不是 succeeded"; }
import json, sys
text = open(sys.argv[1]).read()
receipt = json.loads(text[text.index('{'):])
assert receipt["status"] == "succeeded", receipt["status"]
PY
python3 deploy.py --config "$ROOT/deploy-node.json" --status | tee "$WORK/status.json" >/dev/null
grep -q "$COMMIT" "$WORK/status.json" || fail "--status 没报告当前提交 $COMMIT"

step "4. 网页看板（README「登记手机，接入 agent」末尾）"
PASS=$(cat "$HG_CONFIG_DIR/dash.pass")
code=$(curl -s -o /dev/null -w '%{http_code}' "$URL/dash/")
[ "$code" = 303 ] || fail "/dash/ 未登录应转到登录页（303），实际 $code"
for page in /dash/ /dash/fleet /dash/skills /dash/datasets /dash/jobs /dash/requirements \
            /dash/command "/dash/command?view=map" /dash/showcase /dash/api/command \
            /dash/api/summary /dash/api/datasets/catalog.html /dash/research/report; do
  code=$(curl -s --noproxy '*' -u "x:$PASS" -o /dev/null -w '%{http_code}' "$URL$page")
  [ "$code" = 200 ] || fail "$page 带查看口令应为 200，实际 $code"
done
for page in /dash/structure /dash/results; do
  code=$(curl -s --noproxy '*' -u "x:$PASS" -o /dev/null -w '%{http_code}' "$URL$page")
  [ "$code" = 302 ] || fail "$page 退役路由应返回 302，实际 $code"
done

step "5. 管理员命令行与 agent 接入（README「接入外部 agent」）"
export PF_NODE_URL=$URL PF_NODE_TOKEN_FILE=$ROOT/.state/node.token
PF=$REPO/harness-ops/node/pf-node
NODE_ID=$(python3 "$PF" node | python3 -c 'import json,sys; print(json.load(sys.stdin)["node_id"])')
export PF_NODE_ID=$NODE_ID
INVITE=$(python3 "$PF" agents invite --note ci-smoke | grep -oE -m1 'hginv_[A-Za-z0-9_-]+' | head -1)
[ -n "$INVITE" ] || fail "agents invite 没输出邀请码"
unset PF_NODE_TOKEN_FILE PF_NODE_ID
mkdir -p "$WORK/agent/bin"
python3 "$PF" join --invite "$INVITE" --name ci-smoke --token-file "$HOME/.config/hgamey/agent.token" > "$WORK/join.out"
cat > "$WORK/agent/bin/pf-node" <<WRAP
#!/bin/sh
export PF_NODE_URL=$URL
export PF_NODE_ID=$NODE_ID
export PF_NODE_TOKEN_FILE=$HOME/.config/hgamey/agent.token
exec python3 $PF "\$@"
WRAP
chmod +x "$WORK/agent/bin/pf-node"
cd "$WORK/agent"
./bin/pf-node whoami | grep -q '"agent": "ci-smoke"' || fail "whoami 没显示 agent 名字"
./bin/pf-node checkin > /dev/null

step "6. 一个不需要手机的作业（README「使用 / Agent」）"
echo '{"title":"部署冒烟","objective":"验证中心能跑无手机作业"}' > research.json
./bin/pf-node research create research smoke-1 research.json > /dev/null
JOB=$(./bin/pf-node --experiment "$EXPERIMENT_REF" --research smoke-1 --label "部署冒烟：无手机脚本" --detach \
      experiment dataset/capture_checks.py --help 2>/dev/null | tail -1)
[ -n "$JOB" ] || fail "没拿到作业号"
./bin/pf-node wait "$JOB" > wait.out 2>&1 || true
./bin/pf-node status "$JOB" | python3 -c '
import json, sys
job = json.load(sys.stdin)
assert job["phase"] == "finished", job["phase"]
assert job["outcome"] in ("succeeded", "ok", "success") or job.get("exit") == 0, (job["outcome"], job.get("exit"))
'
test -d "pf-node-out/$JOB" || fail "作业产物没下载到 pf-node-out/$JOB"

step "OK：干净环境部署冒烟通过（提交 $COMMIT）"
"$WORK/svc.sh" stop
