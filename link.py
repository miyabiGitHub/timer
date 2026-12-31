"""30分ごとに、別のリポジトリのワークフローを起動する。GitHub Actions の中で実行される(ワークフロー timer)。

1回の実行が「連鎖の1コマ」。始まったらまず次のコマを予約し、そのあと目標の時刻(毎時28分・58分)に起動先へ合図を送る。
次のコマは、待ち時間つきの Environment(wait-1 〜 wait-34。数字が待つ分数)で開始を遅らせる。待っている間は実行環境を使わない。

役割(ROLE):
  main     合図を送る連鎖
  watch    30分ごとに、止まっている連鎖を動かし直す連鎖
  anchor1〜3  6時間ごとに1回だけ動く予備の連鎖。GitHub の障害が長引いて main と watch が両方止まっても、
           待っているだけの予備は影響を受けないので、障害のあとに全体を動かし直せる
  revive   止まっている連鎖を動かすだけ(このリポジトリへの push や、手で実行したとき)
どの回も、始まったときにほかの連鎖が動いているかを確かめ、止まっていれば動かし直す。
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

SLOT = 30 * 60  # 起動の間隔(秒)
OFFSET = 28 * 60  # 目標は毎時28分と58分(:00 と :30 の少し前)
NEAR = 200  # 目標までこの秒数以内なら、目標の時刻まで待ってから合図を送る(それより遠ければすぐ送る)
LEAD = 20  # 待ち時間が明けてから実行が始まるまでの見込み(秒)
MAX_WAIT = 34  # 用意してある Environment は wait-1 〜 wait-34 と、予備の連鎖用の wait-120 / wait-240 / wait-360
LONG = (120, 240, 360)
# 連鎖ごとの (次の回までの分数, 止まっていたとき動かし直すまでの分数)。main の次の回までの分数は plan() が決める。
# 予備の3本は、動かし直すまでの分数を2時間ずつずらしてある(4時間未満の障害なら、どれか1本は待っている間にやり過ごせる)
CHAINS = {"main": (None, 1), "watch": (30, 15), "anchor1": (360, 120), "anchor2": (360, 240), "anchor3": (360, 360)}
RETRY = (10, 10, 20, 30, 60, 60, 60)  # 予約に失敗したとき、次に試すまでの秒数
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"  # github.com(取得できないときの控え)


def until_target(t):
    """時刻 t(秒)から次の目標までの秒数(0〜1799)。"""
    return int(OFFSET - t) % SLOT


def plan(now):
    """main の1コマの段取り: (合図を送るまでに待つ秒数, 次のコマが始まるまでの分数)。

    目標の直前に始まったら目標まで待ち、遅れて始まった(または途中から動かし直した)ら、すぐ送る。
    次のコマは「その次の目標」の少し前に始まるように予約するので、ずれても1コマで元に戻る。"""
    u = until_target(now)
    sleep = u if u <= NEAR else 0
    fired = now + sleep
    gap = 1 + until_target(fired + 1)  # 合図を送ったあと、次の目標までの秒数
    if gap < 240:  # 近すぎる目標は飛ばす(待ち時間は分単位で、始まるまでにも時間がかかる)
        gap += SLOT
    return sleep, max(1, min(MAX_WAIT, int(fired + gap - now - LEAD) // 60))


class Api:
    def __init__(self, env):
        self.base = (env.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
        self.repo, self.token = env["GITHUB_REPOSITORY"], env.get("GH_TOKEN", "")

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                                              "Content-Type": "application/json", "User-Agent": "timer"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            e.close()
            raise OSError(f"HTTP {e.code}") from None
        return json.loads(data) if data else {}

    def runs(self):
        return self.call("GET", f"/repos/{self.repo}/actions/workflows/timer.yml/runs?per_page=100").get("workflow_runs", [])

    def run(self, run_id):
        return self.call("GET", f"/repos/{self.repo}/actions/runs/{run_id}")

    def dispatch(self, ref, role, wait):
        self.call("POST", f"/repos/{self.repo}/actions/workflows/timer.yml/dispatches",
                  {"ref": ref, "inputs": {"role": role, "wait": str(wait)}})

    def host_keys(self):
        try:
            return self.call("GET", "/meta").get("ssh_keys") or [HOST_KEY]
        except (OSError, ValueError):
            return [HOST_KEY]


def created(run):
    return datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).timestamp()


def alive(runs, role, me, now):
    """その役割の、まだ終わっていない実行(自分を除く)。待つはずの時間を40分以上過ぎても終わっていないものは、
    止まっているとみなして数えない。"""
    own, restart = CHAINS[role]
    limit = (max(own or MAX_WAIT, restart) + 40) * 60
    return [r for r in runs if r["id"] != me and r.get("display_title") == role and r.get("status") != "completed"
            and now - created(r) < limit]


def guard(runs, mine, wait, now):
    """連鎖を続けてよいか。だめならその理由(次のコマを予約せずに終わる)。
    待ち時間が効いていないのに続けると、実行が切れ目なく増え続けてしまう。"""
    if not (1 <= wait <= MAX_WAIT or wait in LONG):
        return f"待つ分数が範囲外です: {wait}"
    if now - created(mine) < wait * 60 - 45:
        return f"待ち時間が効いていません(Environment wait-{wait} の設定を確認してください)"
    if sum(now - created(r) < 15 * 60 for r in runs) > 12:
        return "実行が短い間に増えすぎています"
    return None


def fire(key, target, host_keys, out=print, sleep=time.sleep, run=subprocess.run):
    """起動先に合図を送る: 起動先の main と同じ位置に、タグ timer を付け直す(付け直すたびに起動先のワークフローが動く)。
    起動先の名前が記録(公開)に出ないよう、git の出力は表示しない。"""
    if not key or not target:
        out("起動先が設定されていません(Secrets の TIMER_KEY と TIMER_TARGET)")
        return False
    with tempfile.TemporaryDirectory() as d:
        keyfile, hosts, work = Path(d, "key"), Path(d, "hosts"), Path(d, "work")
        keyfile.write_text(key.strip() + "\n")
        keyfile.chmod(0o600)
        hosts.write_text("".join(f"github.com {k}\n" for k in host_keys))
        work.mkdir()
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_SSH_COMMAND": f"ssh -F /dev/null -i {keyfile} -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=20 "
                                  f"-o StrictHostKeyChecking=yes -o UserKnownHostsFile={hosts}"}

        def git(*args):
            try:
                return run(["git", *args], cwd=work, env=env, capture_output=True, timeout=90).returncode
            except subprocess.TimeoutExpired:
                return -1

        for attempt in range(3):
            code = git("init", "--quiet") or git("fetch", "--quiet", "--depth", "1", target, "main")
            if not code:
                git("push", "--quiet", target, ":refs/tags/timer")  # 前回のタグを消す(なければ何もしない)
                code = git("push", "--quiet", target, "FETCH_HEAD:refs/tags/timer")
            if not code:
                out("合図を送りました")
                return True
            out(f"合図を送れませんでした(git の終了コード {code}。{attempt + 1}回目)")
            if attempt < 2:
                sleep(5 * (attempt + 1))
    return False


def main(env=os.environ, now=time.time, sleep=time.sleep, out=print, fire=fire):
    role, me, api = env.get("ROLE") or "revive", int(env["GITHUB_RUN_ID"]), Api(env)
    ref = env.get("GITHUB_REF_NAME") or "main"
    t, ok = now(), True

    def dispatch(to, wait):
        for attempt, pause in enumerate((*RETRY, None)):
            try:
                api.dispatch(ref, to, wait)
                out(f"{to} の次の回を予約しました({wait}分後に開始)")
                return True
            except (OSError, ValueError) as e:
                out(f"{to} の予約に失敗しました({attempt + 1}回目): {e}")
                if pause:
                    sleep(pause)
        return False

    for attempt in range(3):  # いまある実行の一覧。取れなければ何もせずに終わる(もう一方の連鎖が動かし直す)
        try:
            runs = api.runs()
            mine = next((r for r in runs if r["id"] == me), None) or api.run(me)
            break
        except (OSError, ValueError) as e:
            out(f"実行の一覧を取得できませんでした({attempt + 1}回目): {e}")
            sleep(10)
    else:
        return 1
    if role in CHAINS:
        try:
            wait = int(env.get("WAIT") or 0)
        except ValueError:
            wait = 0
        if problem := guard(runs, mine, wait, t):
            out(f"連鎖を止めます: {problem}")
            return 1
        pause, ahead = plan(t) if role == "main" else (0, CHAINS[role][0])
        if any(r["id"] > me for r in alive(runs, role, me, t)):
            out("同じ役割の新しい回が既にあるので、この回からは予約しません")
        else:
            ok = dispatch(role, ahead)
    for other, (_, restart) in CHAINS.items():  # ほかの連鎖が止まっていたら動かす
        if other != role and not alive(runs, other, me, t):
            out(f"{other} の連鎖が見当たらないので、動かします")
            ok = dispatch(other, restart) and ok
    if role == "main":
        sleep(max(0, t + pause - now()))  # 予約に手間取った分は差し引く
        ok = fire(env.get("TIMER_KEY", ""), env.get("TIMER_TARGET", ""), api.host_keys(), out, sleep) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
