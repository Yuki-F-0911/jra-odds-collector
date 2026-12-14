"""開催日のオッズを、発走までの残り時間に応じた間隔で取り続ける。

GitHub Actions の定期実行は数時間遅れたり間引かれたりするため、1回の起動で長時間ループする。
ジョブの上限（6時間）が近づいたら終了し、残りがあればワークフロー側が後継のジョブを起動する。

    python -m collector.loop --store store --max-minutes 340
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from collector.odds import ScheduledRace, append_rows, discover_schedule, snapshot_race

# (発走までの残り分の上限, 取得間隔の分)。発走直前ほど細かく取る
INTERVALS = [(10, 1), (30, 5), (90, 10), (24 * 60, 30)]
AFTER_POST_INTERVAL_MIN = 5
GIVE_UP_AFTER_POST_MIN = 60  # 確定オッズが出ないまま発走からこの分を過ぎたら諦める
FIRST_CAPTURE_BEFORE_MIN = 150  # 最初のレースのこの分前から取り始める
PUSH_INTERVAL_SEC = 300
TICK_SEC = 15
SCHEDULE_ATTEMPTS = 3
SCHEDULE_RETRY_SEC = 60
JST = timezone(timedelta(hours=9))
# 組合せが多い券種は取得回数を絞る。発走までの残り分の区切りごとに1回ずつ（最初の区切りより前は朝の1回）。
# 18頭で馬連153・3連複816通りあり、毎回取るとデータが数倍になるため。
SPARSE_WINDOWS = {"umaren": [90, 60, 30, 15, 10, 5, 2], "trio": [30, 10, 4]}


def interval_minutes(minutes_to_post: float) -> float:
    if minutes_to_post <= 0:
        return AFTER_POST_INTERVAL_MIN
    for upper, interval in INTERVALS:
        if minutes_to_post <= upper:
            return interval
    return INTERVALS[-1][1]


def sparse_window(bet_type: str, minutes_to_post: float) -> str | None:
    """その時点が属する区切りの名前。発走後は取らない（None）。"""
    if minutes_to_post <= 0:
        return None
    windows = SPARSE_WINDOWS[bet_type]
    inside = [w for w in windows if minutes_to_post <= w]
    return f"le{min(inside)}" if inside else "early"


def bet_types_for(race: ScheduledRace, bet_types: list[str], state: dict, minutes_to_post: float) -> list[str]:
    """今回取る券種。間引き対象は区切りごとに1回だけ取り、取った区切りを state に記録する。"""
    done = state.setdefault("sparse_done", {}).setdefault(race.yahoo_race_id, {})
    chosen = []
    for bet_type in bet_types:
        if bet_type not in SPARSE_WINDOWS:
            chosen.append(bet_type)
            continue
        window = sparse_window(bet_type, minutes_to_post)
        if window is not None and window not in done.get(bet_type, []):
            chosen.append(bet_type)
            done.setdefault(bet_type, []).append(window)
    return chosen


def due_races(schedule: list[ScheduledRace], state: dict, *, race_date: date, now: datetime) -> list[ScheduledRace]:
    finalized = set(state["finalized"])
    due = []
    for race in schedule:
        if race.yahoo_race_id in finalized:
            continue
        minutes_to_post = (race.post_at(race_date) - now).total_seconds() / 60
        if minutes_to_post < -GIVE_UP_AFTER_POST_MIN:
            continue
        last = state["last_capture"].get(race.yahoo_race_id)
        # 間隔ちょうどだとティックのずれで1回飛ばすことがあるので少し早めに取る
        if last is None or (now - datetime.fromisoformat(last)).total_seconds() >= interval_minutes(minutes_to_post) * 60 - TICK_SEC:
            due.append((minutes_to_post, race))
    return [race for _, race in sorted(due, key=lambda item: abs(item[0]))]


def remaining(schedule: list[ScheduledRace], state: dict, *, race_date: date, now: datetime) -> list[ScheduledRace]:
    finalized = set(state["finalized"])
    limit = timedelta(minutes=GIVE_UP_AFTER_POST_MIN)
    return [r for r in schedule if r.yahoo_race_id not in finalized and now <= r.post_at(race_date) + limit]


def git_push(store: Path, message: str) -> None:
    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(store), *args], capture_output=True, text=True)

    git("add", "-A")
    if git("diff", "--cached", "--quiet").returncode == 0:
        return
    git("-c", "user.name=odds-collector", "-c", "user.email=odds-collector@users.noreply.github.com",
        "commit", "--quiet", "-m", message)
    branch = os.environ.get("DATA_BRANCH", "data")
    for _ in range(3):
        if git("push", "--quiet", "origin", f"HEAD:{branch}").returncode == 0:
            return
        git("pull", "--quiet", "--rebase", "origin", branch)
    print("push_failed", flush=True)


def write_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def jst_now() -> datetime:
    return datetime.now(JST).replace(tzinfo=None)


def discover_with_retry(race_date: date, deadline: float) -> list[ScheduledRace]:
    for attempt in range(1, SCHEDULE_ATTEMPTS + 1):
        try:
            return discover_schedule(race_date)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"race_date={race_date} schedule_attempt={attempt}/{SCHEDULE_ATTEMPTS} error={error!r}", flush=True)
            if attempt == SCHEDULE_ATTEMPTS or time.monotonic() + SCHEDULE_RETRY_SEC >= deadline:
                raise
            time.sleep(SCHEDULE_RETRY_SEC)
    raise AssertionError("unreachable")


def collect_day(race_date: date, store: Path, bet_types: list[str], *, deadline: float, push: bool) -> bool:
    """指定日の残りレースを処理し、収集が必要なレースがあれば True を返す。"""
    day_dir = store / "odds" / f"{race_date:%Y}"
    output = day_dir / f"odds_snapshots_{race_date:%Y%m%d}.csv"
    state_path = day_dir / f"state_{race_date:%Y%m%d}.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}

    if "schedule" not in state:
        schedule = discover_with_retry(race_date, deadline)
        state = {"schedule": [race.__dict__ for race in schedule], "finalized": [], "last_capture": {}}
    else:
        schedule = [ScheduledRace(**item) for item in state["schedule"]]
    if not schedule:
        print(f"race_date={race_date} note=開催なし", flush=True)
        return False
    state.setdefault("last_capture", {})
    print(f"race_date={race_date} races={len(schedule)} finalized={len(state['finalized'])}", flush=True)

    first_post = min(race.post_at(race_date) for race in schedule)
    start_at = first_post - timedelta(minutes=FIRST_CAPTURE_BEFORE_MIN)
    now = jst_now()
    if now < start_at and remaining(schedule, state, race_date=race_date, now=now):
        print(f"race_date={race_date} waiting_until_jst={start_at.isoformat(timespec='minutes')}", flush=True)
    last_push = time.monotonic()
    while True:
        now = jst_now()
        if not remaining(schedule, state, race_date=race_date, now=now):
            break
        seconds_left = deadline - time.monotonic()
        if seconds_left <= 0:
            break
        if now < start_at:
            time.sleep(min(60, seconds_left, (start_at - now).total_seconds()))
            continue
        for race in due_races(schedule, state, race_date=race_date, now=now):
            if time.monotonic() >= deadline:
                break
            minutes_to_post = (race.post_at(race_date) - now).total_seconds() / 60
            types_now = bet_types_for(race, bet_types, state, minutes_to_post)
            rows, finalized = snapshot_race(race, race_date=race_date, bet_types=types_now)
            append_rows(output, rows)
            state["last_capture"][race.yahoo_race_id] = jst_now().isoformat(timespec="seconds")
            if finalized:
                state["finalized"] = sorted(set(state["finalized"]) | {race.yahoo_race_id})
            print(f"{now:%H:%M:%S} {race.track_id}{race.race_number}R post={race.post_time} "
                  f"mtp={minutes_to_post:.0f} types={','.join(types_now)} rows={len(rows)} final={finalized}", flush=True)
        day_dir.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        if push and time.monotonic() - last_push >= PUSH_INTERVAL_SEC:
            git_push(store, f"odds {race_date} {jst_now():%H:%M}")
            last_push = time.monotonic()
        time.sleep(TICK_SEC)

    if push:
        git_push(store, f"odds {race_date} {jst_now():%H:%M}")
    left = remaining(schedule, state, race_date=race_date, now=jst_now())
    print(f"race_date={race_date} done finalized={len(state['finalized'])}/{len(schedule)} remaining={len(left)}", flush=True)
    return bool(left)


def main() -> None:
    parser = argparse.ArgumentParser(description="開催日のオッズを発走時刻に合わせて取り続ける")
    parser.add_argument("--race-date", default="", help="YYYY-MM-DD（省略時はJSTの今日、収集対象がなければ翌日）")
    parser.add_argument("--store", default="store", help="データブランチを置いたディレクトリ")
    parser.add_argument("--bet-types", default="win_place,wide,umaren,trio")
    parser.add_argument("--max-minutes", type=float, default=340, help="この分数で打ち切る（ジョブ上限6時間より短く）")
    parser.add_argument("--no-push", action="store_true", help="git に保存しない（手元での確認用）")
    args = parser.parse_args()
    deadline = time.monotonic() + args.max_minutes * 60
    bet_types = [value.strip() for value in args.bet_types.split(",") if value.strip()]
    store = Path(args.store)
    race_date = date.fromisoformat(args.race_date) if args.race_date else jst_now().date()

    more = collect_day(race_date, store, bet_types, deadline=deadline, push=not args.no_push)
    if not more and not args.race_date:
        more = collect_day(race_date + timedelta(days=1), store, bet_types, deadline=deadline, push=not args.no_push)
    write_output("more", "true" if more else "false")


if __name__ == "__main__":
    main()
