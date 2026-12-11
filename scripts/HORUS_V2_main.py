"""Run one randomized 12-point HORUS v2 velocity scan per local day."""

import random
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, time as local_time, timedelta
from pathlib import Path

import numpy as np

if __package__:
    from .Horusv2_big import slowcontrol
else:
    from Horusv2_big import slowcontrol


class DailyVelocityScan(slowcontrol):
    def __init__(self, schedule_path):
        super().__init__(mode="scan")
        self.schedule_path = schedule_path
        self.scan_vpp_list = np.linspace(0.001, 13.5, 12)
        self.velocity_random = 1
        self.block_unit_time = 300
        self.camera_exposure_time = 1.6e-3
        self.rtd_switch_interval = 20

    def start_instruments(self):
        super().start_instruments()
        self.fast_piezo_drive.output_off()

    def _run_scan(self, stop):
        try:
            for index, vpp in enumerate(self._new_scan_order()):
                if stop.is_set():
                    return
                self.fast_piezo_drive.set_Vpp(vpp)
                self.Vpp_set = vpp
                if index == 0:
                    self.fast_piezo_drive.output_on()
                    self.latest_mode = 0
                if stop.wait(self.block_unit_time):
                    return
                self.latest_block_number += 1
        finally:
            self.fast_piezo_drive.output_off()
            self.Vpp_set = 0
            self.latest_mode = 1

    def velocity_scan_thread(self):
        stop = threading.Event()
        self.latest_mode = 1

        def run():
            duration = self.block_unit_time * len(self.scan_vpp_list)
            with closing(sqlite3.connect(self.schedule_path)) as schedule:
                schedule.execute(
                    """CREATE TABLE IF NOT EXISTS daily_scan (
                        day TEXT PRIMARY KEY,
                        start_at INTEGER NOT NULL,
                        started INTEGER NOT NULL DEFAULT 0
                    )"""
                )
                while not stop.is_set():
                    now = datetime.now().astimezone()
                    day = now.date().isoformat()
                    # Timestamp conversion uses the local offset at the next midnight.
                    midnight = datetime.combine(now.date() + timedelta(days=1), local_time.min).timestamp()
                    earliest_start = int(now.timestamp())
                    # Leave a minute for instrument writes and scheduling overhead.
                    latest_start = int(midnight - duration - 60)

                    if now.timestamp() <= midnight - duration:
                        row = schedule.execute(
                            "SELECT start_at, started FROM daily_scan WHERE day = ?", (day,)
                        ).fetchone()
                        if row is None and earliest_start <= latest_start:
                            proposed_start = random.randint(earliest_start, latest_start)
                            with schedule:
                                result = schedule.execute(
                                    "INSERT OR IGNORE INTO daily_scan (day, start_at) VALUES (?, ?)",
                                    (day, proposed_start),
                                )
                            if result.rowcount:
                                start = datetime.fromtimestamp(proposed_start).astimezone()
                                print(f"[INFO] Daily velocity scan scheduled for {start.isoformat()}", flush=True)
                            continue

                        if row is not None and not row[1]:
                            start_at, _ = row
                            remaining = start_at - now.timestamp()
                            if remaining > 0:
                                stop.wait(min(60, remaining))
                                continue
                            with schedule:
                                claim = schedule.execute(
                                    "UPDATE daily_scan SET started = 1 WHERE day = ? AND started = 0", (day,)
                                )
                            if claim.rowcount:
                                print("[INFO] Starting the daily velocity scan", flush=True)
                                self._run_scan(stop)
                            continue

                    stop.wait(max(0, min(60, midnight - time.time())))

        self._start_worker(stop, run)
        return stop


if __name__ == "__main__":
    controller = DailyVelocityScan(Path.home() / ".horus_v2_daily_scan.sqlite3")
    try:
        controller.start_instruments()
        controller.start_threads()
        time.sleep(5)
        controller.start_data_recording()
    except KeyboardInterrupt:
        print("\n[INFO] KeyboardInterrupt, stopping...")
    finally:
        controller.stop()
