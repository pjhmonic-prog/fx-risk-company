"""업무 일정: 정해진 시각에 AI 직원 업무를 돌린다 (한국 시간 기준).

일정 형식 (schedule.json)
  {"id": "alert_sweep", "job": "alert_sweep", "enabled": true, "last_run": "...",
   "spec": {"every": "hour", "minute": 5, "hours": [9, 18], "weekdays_only": true}}
  every: hour | day | week
  hour  → minute(분), hours=[시작시, 끝시] (포함), weekdays_only
  day   → at="HH:MM", weekdays_only
  week  → weekday(0=월), at="HH:MM"

실행 방법
- `fxcompany run-due` 를 cron 으로 몇 분마다 (예: */5 * * * *)
- 또는 `fxcompany web --scheduler` / `fxcompany scheduler` 가 1분마다 점검
최근 예정 시각(slot)이 마지막 실행보다 뒤면 한 번만 실행한다. 놓친 여러 회차를 몰아서 돌리지 않는다.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

from .store import KST, now, now_iso

JOB_LABELS = {
    "alert_sweep": "환율 알림·손실한도 점검",
    "daily_briefing": "비서실장 아침 브리핑",
    "weekly_reports": "프로 고객사 주간 자문 리포트",
}

JOB_TASK_KIND = {"alert_sweep": "alert_sweep", "daily_briefing": "briefing", "weekly_reports": "weekly_reports"}

DEFAULT_JOBS = [
    {"id": "alert_sweep", "job": "alert_sweep", "enabled": True,
     "spec": {"every": "hour", "minute": 5, "hours": [9, 18], "weekdays_only": True}},
    {"id": "daily_briefing", "job": "daily_briefing", "enabled": True,
     "spec": {"every": "day", "at": "08:30", "weekdays_only": True}},
    {"id": "weekly_reports", "job": "weekly_reports", "enabled": True,
     "spec": {"every": "week", "weekday": 0, "at": "07:00"}},
]

WEEKDAYS = "월화수목금토일"


def validate_spec(spec: dict) -> dict:
    every = spec.get("every")
    if every == "hour":
        m = int(spec.get("minute", 0))
        h = spec.get("hours", [0, 23])
        if not (0 <= m < 60 and len(h) == 2 and 0 <= int(h[0]) <= int(h[1]) <= 23):
            raise ValueError("hour 일정: minute 0~59, hours [시작, 끝] 0~23")
        return {"every": "hour", "minute": m, "hours": [int(h[0]), int(h[1])],
                "weekdays_only": bool(spec.get("weekdays_only", False))}
    if every in ("day", "week"):
        hh, mm = _hm(spec.get("at", "09:00"))
        out = {"every": every, "at": f"{hh:02d}:{mm:02d}"}
        if every == "day":
            out["weekdays_only"] = bool(spec.get("weekdays_only", False))
        else:
            wd = int(spec.get("weekday", 0))
            if not 0 <= wd <= 6:
                raise ValueError("weekday 는 0(월)~6(일)")
            out["weekday"] = wd
        return out
    raise ValueError("every 는 hour | day | week 입니다.")


def _hm(s: str) -> tuple[int, int]:
    try:
        hh, mm = (int(x) for x in str(s).split(":"))
    except ValueError as e:
        raise ValueError("시각은 HH:MM 형식입니다.") from e
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError("시각은 HH:MM 형식입니다.")
    return hh, mm


def _ok_day(spec: dict, d: datetime) -> bool:
    if spec["every"] == "week":
        return d.weekday() == spec["weekday"]
    return not (spec.get("weekdays_only") and d.weekday() >= 5)


def _slots(spec: dict, start: datetime, step: int):
    """start 부터 step(+1/-1) 방향으로 예정 시각을 차례로 만든다."""
    if spec["every"] == "hour":
        cur = start.replace(minute=spec["minute"], second=0, microsecond=0)
        if step < 0 and cur > start:
            cur -= timedelta(hours=1)
        if step > 0 and cur <= start:
            cur += timedelta(hours=1)
        for _ in range(24 * 15):
            if _ok_day(spec, cur) and spec["hours"][0] <= cur.hour <= spec["hours"][1]:
                yield cur
            cur += timedelta(hours=step)
    else:
        hh, mm = _hm(spec["at"])
        cur = start.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if step < 0 and cur > start:
            cur -= timedelta(days=1)
        if step > 0 and cur <= start:
            cur += timedelta(days=1)
        for _ in range(15):
            if _ok_day(spec, cur):
                yield cur
            cur += timedelta(days=step)


def last_slot(spec: dict, at: datetime) -> datetime | None:
    return next(_slots(validate_spec(spec), at.astimezone(KST), -1), None)


def next_slot(spec: dict, at: datetime) -> datetime | None:
    return next(_slots(validate_spec(spec), at.astimezone(KST), +1), None)


def describe(spec: dict) -> str:
    spec = validate_spec(spec)
    if spec["every"] == "hour":
        days = "평일 " if spec["weekdays_only"] else "매일 "
        return f"{days}{spec['hours'][0]}~{spec['hours'][1]}시 매시 {spec['minute']:02d}분"
    if spec["every"] == "day":
        return f"{'평일' if spec['weekdays_only'] else '매일'} {spec['at']}"
    return f"매주 {WEEKDAYS[spec['weekday']]}요일 {spec['at']}"


def ensure_schedule(store) -> list[dict]:
    """일정이 없으면 기본 일정을 만든다. 처음 만들 때는 지금을 마지막 실행으로 잡아 바로 몰아 돌지 않게 한다."""
    jobs = store.schedule()
    known = {j["id"] for j in jobs}
    added = False
    for d in DEFAULT_JOBS:
        if d["id"] not in known:
            jobs.append({**d, "spec": dict(d["spec"]), "last_run": now_iso(), "last_task": None})
            added = True
    if added:
        store.save_schedule(jobs)
    return jobs


def schedule_view(store, at: datetime | None = None) -> list[dict]:
    at = at or now()
    out = []
    for j in ensure_schedule(store):
        nxt = next_slot(j["spec"], at) if j.get("enabled", True) else None
        out.append({**j, "label": JOB_LABELS.get(j["job"], j["job"]), "when": describe(j["spec"]),
                    "next_run": nxt.isoformat(timespec="minutes") if nxt else None})
    return out


def due_jobs(store, at: datetime | None = None) -> list[dict]:
    at = (at or now()).astimezone(KST)
    out = []
    for j in ensure_schedule(store):
        if not j.get("enabled", True):
            continue
        slot = last_slot(j["spec"], at)
        if slot is None:
            continue
        last = datetime.fromisoformat(j["last_run"]) if j.get("last_run") else None
        if last is None or last < slot:
            out.append({**j, "slot": slot})
    return out


def run_due(office, at: datetime | None = None, background: bool = False) -> list[dict]:
    """예정 시각이 지난 업무를 실행. 실행 전에 last_run 을 먼저 기록해 중복 실행을 막는다."""
    ran = []
    for j in due_jobs(office.store, at):
        with office.store.locked():
            cur = next((x for x in office.store.schedule() if x["id"] == j["id"]), None)
            if cur and cur.get("last_run") and datetime.fromisoformat(cur["last_run"]) >= j["slot"]:
                continue  # 다른 프로세스가 먼저 실행
            t = office.queue(JOB_TASK_KIND[j["job"]])
            office.store.update_job(j["id"], last_run=j["slot"].isoformat(timespec="seconds"), last_task=t["id"])
        office.store.log("scheduler", "job", f"일정 실행: {JOB_LABELS.get(j['job'], j['job'])}", task_id=t["id"])
        if background:
            office.run_async(t["id"])
        else:
            try:
                office.run_task(t["id"])
            except Exception:  # noqa: BLE001 - 업무 실패는 tasks 에 기록됨
                pass
        ran.append({"job": j["id"], "task_id": t["id"]})
    return ran


def run_now(office, job_id: str, background: bool = True) -> dict:
    j = next((x for x in ensure_schedule(office.store) if x["id"] == job_id), None)
    if j is None:
        raise KeyError(f"일정 없음: {job_id}")
    t = office.queue(JOB_TASK_KIND[j["job"]])
    office.store.update_job(job_id, last_task=t["id"])
    office.store.log("owner", "job", f"수동 실행: {JOB_LABELS.get(j['job'], j['job'])}", task_id=t["id"])
    if background:
        office.run_async(t["id"])
    else:
        office.run_task(t["id"])
    return office.store.task(t["id"])


def loop(office, interval: int = 60, stop=None) -> None:
    """간단한 상주 스케줄러. stop 은 threading.Event (없으면 무한)."""
    office.store.fail_stale_tasks()
    while not (stop and stop.is_set()):
        try:
            run_due(office, background=False)
        except Exception as e:  # noqa: BLE001
            office.store.log("scheduler", "error", f"스케줄러 오류: {e}")
        if stop:
            stop.wait(interval)
        else:
            time.sleep(interval)
