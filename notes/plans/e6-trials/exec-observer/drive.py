"""How whole.txt and killed.txt were made: the exec observer for real, in a disposable container.

With bpftrace v0.27.1's static build (bpftrace-aarch64, sha256
ad159222808d799eaa85424001535836314cf21977a71686b7b7c091b5195672) and
scripts/previous_suite_execs.py in one folder, mounted at /w:

    docker run --rm --privileged --pid=host --name mendari-exec-proof -v "$FOLDER:/w" \
      python:3.12-slim sh -c 'mount -t tracefs none /sys/kernel/tracing; python3 /w/drive.py'
"""

import importlib.util, json, os, signal, subprocess, sys, time
spec = importlib.util.spec_from_file_location("x", "/w/previous_suite_execs.py")
x = importlib.util.module_from_spec(spec); sys.modules["x"] = x; spec.loader.exec_module(x)
os.makedirs("/w/proof", exist_ok=True)
open("/tmp/execs.bt", "w").write(x.PROGRAM)

def observe(name, commands, kill=False):
    path = f"/w/proof/{name}.txt"
    out = open(path, "wb")
    bpf = subprocess.Popen(["/w/bpftrace", "-B", "line", "/tmp/execs.bt"], stdout=out, stderr=subprocess.DEVNULL)
    while not open(path, "rb").read().startswith(b"begin\t"):
        assert bpf.poll() is None
        time.sleep(0.2)
    root = x.own_process()
    launches = {}
    for label, command in commands.items():
        at = time.monotonic_ns()
        p = subprocess.Popen(command)
        raw = open(f"/proc/{p.pid}/stat", "rb").read()
        launches[label] = {"at": at, "process": [p.pid, int(raw[raw.rindex(b")") + 2:].split()[19])]}
        p.wait()
    time.sleep(0.5)
    bpf.send_signal(signal.SIGKILL if kill else signal.SIGINT); bpf.wait(); out.close()
    json.dump({"root": list(root), "launches": launches}, open(f"/w/proof/{name}.json", "w"), indent=1)
    record = x.read(open(path).read(), root)
    print(name, "faults:", record["faults"])
    for p in record["processes"]:
        print("  ", p["process"], "made by", p["maker"], [(e["exe"], e["path"]) for e in p["execs"]], "ended" if p["exits"] else "no end")
    for label, launch in launches.items():
        print("  ", label, "->", x.account(record, launch) or x.NO_PYTHON)

observe("whole", {
    "bash -c 'sh -c /bin/true'": ["bash", "-c", "sh -c /bin/true; true"],
    "bash -c 'sh -c python3'": ["bash", "-c", "sh -c 'python3 -c pass'; true"],
})
observe("killed", {"bash -c 'sh -c /bin/true'": ["bash", "-c", "sh -c /bin/true; true"]}, kill=True)
