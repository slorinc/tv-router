"""Monitor sustained system-wide CPU and memory pressure."""
import logging
import subprocess
import time

INTERVAL = 10
SUSTAINED = 300
RECOVERY = 60
ALERT_BIN = "/usr/local/bin/tvrouter-alert"
log = logging.getLogger("tvrouter-resources")


def cpu_times() -> tuple[int, int]:
    with open("/proc/stat") as file:
        fields = [int(value) for value in file.readline().split()[1:]]
    if len(fields) < 5:
        raise ValueError("Invalid /proc/stat CPU counters")
    # guest and guest_nice are already included in user and nice.
    return fields[3] + fields[4], sum(fields[:8])


def memory_usage() -> float:
    with open("/proc/meminfo") as file:
        fields = {parts[0].rstrip(":"): int(parts[1])
                  for line in file if len(parts := line.split()) >= 2}
    total, available = fields["MemTotal"], fields["MemAvailable"]
    if total <= 0 or not 0 <= available <= total:
        raise ValueError("Invalid /proc/meminfo memory counters")
    return 100 * (total - available) / total


class Threshold:
    def __init__(self, name: str, high: int) -> None:
        self.name, self.high = name, high
        self.alerted = False
        self.since: float | None = None

    def update(self, value: float, now: float) -> str | None:
        condition = value <= self.high - 5 if self.alerted else value >= self.high
        if not condition:
            self.since = None
            return None
        if self.since is None:
            self.since = now
        if now - self.since < (RECOVERY if self.alerted else SUSTAINED):
            return None
        self.alerted = not self.alerted
        self.since = None
        if self.alerted:
            return f"⚠️ TV router – high {self.name} usage: {value:.0f}% (at least {self.high}% for 5 minutes)"
        return f"✅ TV router – {self.name} usage recovered: {value:.0f}%"


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    cpu, memory = Threshold("CPU", 80), Threshold("memory", 90)
    previous_idle, previous_total = cpu_times()
    children: list[subprocess.Popen] = []
    while True:
        time.sleep(INTERVAL)
        idle, total = cpu_times()
        elapsed, idle_elapsed = total - previous_total, idle - previous_idle
        previous_idle, previous_total = idle, total
        if elapsed <= 0 or not 0 <= idle_elapsed <= elapsed:
            raise ValueError("Invalid CPU counter delta")
        now = time.monotonic()
        values = ((cpu, 100 * (elapsed - idle_elapsed) / elapsed), (memory, memory_usage()))
        children = [child for child in children if child.poll() is None]
        for threshold, value in values:
            message = threshold.update(value, now)
            if message:
                log.warning("%s", message)
                children.append(subprocess.Popen([ALERT_BIN, message], start_new_session=True))


if __name__ == "__main__":
    main()
