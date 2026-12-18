# SPDX-License-Identifier: Apache-2.0
"""How the records here were made: the exec observer for real, in a disposable container.

With bpftrace v0.27.1's static build (bpftrace-aarch64, sha256
ad159222808d799eaa85424001535836314cf21977a71686b7b7c091b5195672) and
scripts/previous_suite_execs.py in one folder, mounted at /w:

    docker run --rm --privileged --pid=host --name mendari-exec-proof -v "$FOLDER:/w" \
      python:3.12-slim sh -c 'mount -t tracefs none /sys/kernel/tracing; python3 /w/drive.py'

The container runs as root, so `sudo -n` is a stand-in that runs what it is given. `start` and
`stop` are the module's own: `start` returns once its marker showed every probe attached, and
`stop` keeps bpftrace's output (NAME.execs.txt.gz, NAME.execs.err) beside NAME.json; NAME.txt is
the same output, uncompressed, to read.
"""

import importlib.util, json, shutil, signal, subprocess, sys, time
from pathlib import Path

spec = importlib.util.spec_from_file_location("x", "/w/previous_suite_execs.py")
x = importlib.util.module_from_spec(spec); sys.modules["x"] = x; spec.loader.exec_module(x)
proof = Path("/w/proof"); proof.mkdir(exist_ok=True)
sudo = Path("/usr/local/bin/sudo")
sudo.write_text('#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n'); sudo.chmod(0o755)

def observe(name, commands, kill=False):
    folder = Path(f"/tmp/{name}"); folder.mkdir()
    observer = x.start("/w/bpftrace", folder)
    root = x.own_process()
    launches = {}
    for label, command in commands.items():
        at = time.monotonic_ns()
        p = subprocess.Popen(command)
        raw = open(f"/proc/{p.pid}/stat", "rb").read()
        launches[label] = {"at": at, "process": [p.pid, int(raw[raw.rindex(b")") + 2:].split()[19])]}
        p.wait()
    time.sleep(0.5)
    if kill:
        observer.process.send_signal(signal.SIGKILL)
    record = x.stop(observer, root, proof / name)
    shutil.copyfile(folder / "execs.txt", proof / f"{name}.txt")
    json.dump({"root": list(root), "launches": launches}, open(proof / f"{name}.json", "w"), indent=1)
    print(name, "faults:", record["faults"], "begin", record["begin"], "watching", record["watching"])
    for p in record["processes"]:
        print("  ", p["process"], "made by", p["maker"], [(e["exe"], e["path"]) for e in p["execs"]], "ended" if p["exits"] else "no end")
    for label, launch in launches.items():
        print("  ", label, "at", launch["at"], "->", x.account(record, launch) or x.NO_PYTHON)

observe("whole", {
    "bash -c 'sh -c /bin/true'": ["bash", "-c", "sh -c /bin/true; true"],
    "bash -c 'sh -c python3'": ["bash", "-c", "sh -c 'python3 -c pass'; true"],
})
observe("killed", {"bash -c 'sh -c /bin/true'": ["bash", "-c", "sh -c /bin/true; true"]}, kill=True)
