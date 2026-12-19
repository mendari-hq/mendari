# SPDX-License-Identifier: Apache-2.0
"""A process whose main thread ends (pthread_exit) while a worker runs on and execs /bin/true.

Run under the observer (scripts/previous_suite_execs.py, bpftrace 0.27.1 aarch64, the same container
as drive.py): thread-exit.txt is what it printed. The one exit of the process comes after the
worker's exec, so the process counts as ended only once its last thread has.
"""
import ctypes, threading, time, os
def worker():
    time.sleep(0.5)
    os.execv("/bin/true", ["/bin/true"])
threading.Thread(target=worker).start()
ctypes.CDLL(None).pthread_exit(None)
