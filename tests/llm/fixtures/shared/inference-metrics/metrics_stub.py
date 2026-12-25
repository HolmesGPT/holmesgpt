#!/usr/bin/env python3
"""Serve synthetic Prometheus metrics described by a JSON profile.

HolmesGPT evals use this to stand in for GPU software (a vLLM server, the
NVIDIA DCGM exporter) on clusters that have no GPU. Standard library only, so
it runs on a plain python image. See README.md in this folder.

Usage:
  python3 metrics_stub.py --profile P                    # serve
  python3 metrics_stub.py --profile P --render           # print /metrics once and exit
  python3 metrics_stub.py --profile P --render --at 420  # as it will look 420 s after start

The profile path can also come from PROFILE_PATH (default /etc/app/profile.json).
vLLM-style arguments are accepted so the pod spec looks like a vLLM server:
--served-model-name (or --model) sets ${SERVED_MODEL_NAME} for the profile,
--port sets the port, and any other argument is ignored.
"""

import argparse
import json
import math
import os
import random
import re
import signal
import sys
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

START_TIME = time.time()
ELAPSED_OVERRIDE = None  # set by --at, to render a moment in the timeline
VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::([^}]*))?\}")
METRIC_TYPES = ("gauge", "counter", "histogram")


# ---------------------------------------------------------------- profile


def substitute(text):
    """Replace ${VAR} with an env var, and ${GPU_UUID:n} with a stable UUID.

    The UUID depends on NODE_NAME and the GPU index, so each node gets its own
    GPU UUIDs and they stay the same across restarts.
    """

    def replace(match):
        name, arg = match.group(1), match.group(2)
        if name == "GPU_UUID":
            seed = f"{os.environ.get('NODE_NAME', '')}/{arg or '0'}"
            return "GPU-" + str(uuid.uuid5(uuid.NAMESPACE_DNS, seed))
        return os.environ.get(name, "")

    return VAR_PATTERN.sub(replace, text)


def expand(obj):
    """Apply substitute() to every string in the profile, keys included."""
    if isinstance(obj, str):
        return substitute(obj)
    if isinstance(obj, list):
        return [expand(item) for item in obj]
    if isinstance(obj, dict):
        return {substitute(key): expand(value) for key, value in obj.items()}
    return obj


def load_profile(path):
    with open(path, encoding="utf-8") as handle:
        profile = expand(json.load(handle))

    timeline = load_timeline(profile.get("timeline", []))
    common_labels = profile.get("labels", {})
    overrides = profile.get("node_overrides", {}).get(os.environ.get("NODE_NAME", ""), {})

    for metric in profile.get("metrics", []):
        name = metric.get("name")
        if metric.get("type") not in METRIC_TYPES:
            fail(f"metric {name}: type must be one of {METRIC_TYPES}")
        # A metric with one series can put its fields on the metric itself.
        if "series" not in metric:
            metric["series"] = [{k: v for k, v in metric.items() if k not in ("name", "type", "help")}]
        override = overrides.get(name, {})
        for series in metric["series"]:
            labels = dict(common_labels)
            labels.update(series.get("labels", {}))
            labels.update(override.get("labels", {}))
            series.update({k: v for k, v in override.items() if k != "labels"})
            series["labels"] = labels
            series["segments"] = build_segments(name, series, timeline)
            if metric["type"] == "histogram":
                for segment in series["segments"]:
                    check_histogram(name, segment["fields"])
                    if segment["fields"]["buckets"] != series["segments"][0]["fields"]["buckets"]:
                        fail(f"histogram {name}: every phase must use the same buckets")
    return profile


def load_timeline(timeline):
    """Turn [{"name", "duration"}, ...] into phases with start and end times.

    Every phase but the last needs a duration. The last phase runs forever; if
    it has a duration, that only sets how long its ramp ("to") takes.
    """
    phases, start = [], 0.0
    for index, phase in enumerate(timeline):
        name, duration = phase.get("name"), phase.get("duration")
        is_last = index == len(timeline) - 1
        if not name:
            fail(f"timeline phase {index}: needs a name")
        if duration is None and not is_last:
            fail(f"timeline phase {name}: needs a duration (only the last phase may omit it)")
        if duration is not None and float(duration) <= 0:
            fail(f"timeline phase {name}: duration must be above 0")
        ramp = float(duration) if duration is not None else None
        end = math.inf if is_last else start + float(duration)
        phases.append({"name": name, "start": start, "end": end, "ramp": ramp})
        start = end
    return phases


def build_segments(metric_name, series, timeline):
    """List the fields in force for this series in each phase of the timeline.

    A series sets per-phase values in "phases": {"<phase name>": {fields}}.
    A phase the series does not mention uses the series' own fields.
    """
    base = {k: v for k, v in series.items() if k not in ("phases", "labels", "segments")}
    per_phase = series.get("phases", {})
    known = {phase["name"] for phase in timeline}
    for phase_name in per_phase:
        if phase_name not in known:
            fail(f"metric {metric_name}: phase '{phase_name}' is not in the timeline {sorted(known)}")
    if not timeline:
        return [{"start": 0.0, "end": math.inf, "ramp": None, "fields": base}]
    return [
        {"start": p["start"], "end": p["end"], "ramp": p["ramp"], "fields": {**base, **per_phase.get(p["name"], {})}}
        for p in timeline
    ]


def check_histogram(name, fields):
    buckets, fractions = fields.get("buckets", []), fields.get("distribution", [])
    if buckets != sorted(buckets):
        fail(f"histogram {name}: buckets must be in ascending order")
    if len(fractions) != len(buckets) + 1:
        fail(f"histogram {name}: distribution needs {len(buckets) + 1} values (one per bucket, plus one above the last)")
    if abs(sum(fractions) - 1.0) > 0.001:
        fail(f"histogram {name}: distribution must add up to 1.0, got {sum(fractions):.4f}")
    if "rate" not in fields or "mean" not in fields:
        fail(f"histogram {name}: needs rate and mean")


def fail(message):
    print(f"profile error: {message}", file=sys.stderr, flush=True)
    sys.exit(2)


# ---------------------------------------------------------------- values


def elapsed():
    """Seconds since start: the position in the timeline."""
    return ELAPSED_OVERRIDE if ELAPSED_OVERRIDE is not None else time.time() - START_TIME


def current_segment(series, now):
    for segment in series["segments"]:
        if segment["start"] <= now < segment["end"]:
            return segment
    return series["segments"][-1]


def time_in(segment, now):
    """Seconds of this segment that have passed by `now` (0 if not started)."""
    return max(0.0, min(now, segment["end"]) - segment["start"])


def gauge_value(series, now):
    segment = current_segment(series, now)
    fields = segment["fields"]
    value = float(fields.get("value", 0))
    # "to": move in a straight line from value to "to" across the phase.
    if "to" in fields and segment["ramp"]:
        progress = min(1.0, (now - segment["start"]) / segment["ramp"])
        value += (float(fields["to"]) - value) * progress
    jitter = float(fields.get("jitter", 0))
    if jitter:
        value += random.uniform(-jitter, jitter)
    value = min(max(value, fields.get("min", 0.0)), fields.get("max", math.inf))
    if "decimals" in fields:
        value = round(value, int(fields["decimals"]))
    return value


def counter_value(series, now):
    # Each phase adds rate x seconds spent in it, so rate() in PromQL returns
    # the current phase's rate, and the counter never goes down.
    total = float(series["segments"][0]["fields"].get("start", 0))
    for segment in series["segments"]:
        total += float(segment["fields"].get("rate", 0)) * time_in(segment, now)
    return math.floor(total)


def histogram_lines(name, series, now):
    first = series["segments"][0]["fields"]
    buckets = first["buckets"]
    # Observations from before start use the first phase's shape.
    start_count = float(first.get("start_count", 0))
    count = start_count
    bucket_counts = [start_count * c for c in cumulative(first["distribution"])]
    total = start_count * float(first["mean"])
    # Each phase adds its own observations with its own shape and mean.
    for segment in series["segments"]:
        fields = segment["fields"]
        added = float(fields["rate"]) * time_in(segment, now)
        count += added
        total += added * float(fields["mean"])
        for i, fraction in enumerate(cumulative(fields["distribution"])):
            bucket_counts[i] += added * fraction

    lines = []
    for bound, bucket_count in zip(buckets, bucket_counts):
        bucket_labels = dict(series["labels"], le=format_number(float(bound)))
        lines.append(f"{name}_bucket{format_labels(bucket_labels)} {math.floor(bucket_count)}")
    lines.append(f"{name}_bucket{format_labels(dict(series['labels'], le='+Inf'))} {math.floor(count)}")
    lines.append(f"{name}_sum{format_labels(series['labels'])} {format_number(total)}")
    lines.append(f"{name}_count{format_labels(series['labels'])} {math.floor(count)}")
    return lines


def cumulative(fractions):
    """Running totals of the distribution, one per bucket (the +Inf share is dropped)."""
    totals, running = [], 0.0
    for fraction in fractions[:-1]:
        running += fraction
        totals.append(running)
    return totals


# ---------------------------------------------------------------- output


def format_number(value):
    return repr(float(value))


def format_labels(labels):
    if not labels:
        return ""
    escaped = (str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"') for v in labels.values())
    return "{" + ",".join(f'{k}="{v}"' for k, v in zip(labels.keys(), escaped)) + "}"


def render_metrics(profile):
    """Return the /metrics body in Prometheus text format."""
    now = elapsed()
    lines = []
    for metric in profile.get("metrics", []):
        name, kind = metric["name"], metric["type"]
        if metric.get("help"):
            lines.append(f"# HELP {name} {metric['help']}")
        lines.append(f"# TYPE {name} {kind}")
        for series in metric["series"]:
            if kind == "gauge":
                lines.append(f"{name}{format_labels(series['labels'])} {format_number(gauge_value(series, now))}")
            elif kind == "counter":
                lines.append(f"{name}{format_labels(series['labels'])} {format_number(counter_value(series, now))}")
            else:
                lines.extend(histogram_lines(name, series, now))
    return "\n".join(lines) + "\n"


def log_fields(profile):
    """Values for log templates: {ts}, plus each series that sets an "alias".

    A gauge alias gives its current value. A counter alias gives its current rate.
    """
    now = elapsed()
    fields = {"ts": datetime.now().strftime(profile.get("log", {}).get("time_format", "%m-%d %H:%M:%S"))}
    for metric in profile.get("metrics", []):
        for series in metric["series"]:
            alias = series.get("alias")
            if not alias:
                continue
            if metric["type"] == "gauge":
                fields[alias] = gauge_value(series, now)
            else:
                fields[alias] = float(current_segment(series, now)["fields"].get("rate", 0))
    return fields


def write_logs(profile):
    log = profile.get("log", {})
    for line in log.get("startup", []):
        print(line.format(**log_fields(profile)), flush=True)
    template, interval = log.get("template"), float(log.get("interval_seconds", 10))
    while template:
        time.sleep(interval)
        print(template.format(**log_fields(profile)), flush=True)


# ---------------------------------------------------------------- server


def make_handler(profile):
    endpoints = profile.get("endpoints", {})

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/metrics":
                self.reply(200, render_metrics(profile), "text/plain; version=0.0.4; charset=utf-8")
            elif path in endpoints:
                endpoint = endpoints[path]
                body = endpoint.get("body", "")
                if isinstance(body, (dict, list)):
                    self.reply(endpoint.get("status", 200), json.dumps(body), "application/json")
                else:
                    self.reply(endpoint.get("status", 200), str(body), "text/plain; charset=utf-8")
            else:
                self.reply(404, '{"detail":"Not Found"}', "application/json")

        def reply(self, status, body, content_type):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass  # no access log: the profile decides what the pod logs say

    return Handler


def main():
    global ELAPSED_OVERRIDE
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", default=os.environ.get("PROFILE_PATH", "/etc/app/profile.json"))
    parser.add_argument("--render", action="store_true", help="print /metrics once and exit")
    parser.add_argument("--at", type=float, help="with --render: seconds after start to show")
    parser.add_argument("--model", help="vLLM-style; used as the model name if --served-model-name is not set")
    parser.add_argument("--served-model-name", help="vLLM-style; available to the profile as ${SERVED_MODEL_NAME}")
    parser.add_argument("--port", type=int, help="vLLM-style; overrides the profile's port")
    # No positional arguments, so the value of an unknown option such as
    # "--max-num-seqs 256" is ignored with it instead of being misread.
    args, _ignored = parser.parse_known_args()

    model_name = args.served_model_name or args.model
    if model_name:
        os.environ["SERVED_MODEL_NAME"] = model_name
    profile = load_profile(args.profile)
    if args.render:
        ELAPSED_OVERRIDE = args.at
        sys.stdout.write(render_metrics(profile))
        return

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    crash = profile.get("log", {}).get("exit")
    if crash:
        # A server that fails while starting: log startup, wait, log the
        # error lines and exit. Kubernetes restarts it: CrashLoopBackOff.
        fields = log_fields(profile)
        for line in profile["log"].get("startup", []):
            print(line.format(**fields), flush=True)
        time.sleep(float(crash.get("after_seconds", 3)))
        for line in crash.get("lines", []):
            print(line.format(**log_fields(profile)), flush=True)
        sys.exit(int(crash.get("code", 1)))

    port = int(os.environ.get("PORT") or args.port or profile.get("port", 8000))
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(profile))
    threading.Thread(target=write_logs, args=(profile,), daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
