"""Commands and files in a capsule for framework integrations, on the ``capsulate`` SDK.

Kept byte for byte the same in every Capsulate integration package (langchain-capsulate, hermes-capsulate,
inspect-capsulate, harbor-capsulate); the copies are checked to be identical.

A capsule's exec API runs one command per call and, on its own timeout, leaves the command running. One call through
api.capsulate.dev also ends after about two minutes. So every command here runs as a job in the capsule: one call
starts it with its output going to files and waits up to a minute for it there; a command that ends within that
minute (most do) answers in that same call. A longer one is waited for in further calls of at most a minute each. The
timeout is enforced in the capsule (``timeout``, which kills the command's process group), and a command that outlives
it, or that the caller cancels, is killed with its whole session. Nothing here needs Python in the capsule: only a
POSIX shell and coreutils.

A command never runs twice. A finished job leaves a tombstone (``<job>.end``, its exit code, removed after a day) when
its folder goes, and a start whose job folder or tombstone already exists only reports on that job. So a start asked
again after the network dropped an answer finds the job it started, running or finished, and never starts it again;
when the job finished and its answer was lost, the call fails with ``AnswerLost`` (the exit code is kept) instead.
"""

from __future__ import annotations

import base64
import re
import shlex
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from capsulate import CapsulateError, Capsule

#: Bytes written in one files API call. The API's contract allows 32 MiB, but production answers a bare 502 from
#: about 6 MiB written in one call (checked 2026-12-20; base64 of 6 MiB passes the 8 MB message limit), so larger
#: files go in parts of this size and are joined in the capsule.
FILE_WRITE_PART_BYTES = 2 << 20
#: Bytes read in one files API call: production answers a bare 502 from about 2.5 MiB read in one call (checked
#: 2026-12-20), so larger files are read in parts of this size.
FILE_READ_PART_BYTES = 1 << 20
#: Command lines and stdin larger than this are staged through the files API (one guest call carrying more than
#: about 220 KB gets no answer).
INLINE_MAX_BYTES = 96 << 10
#: Output past this many bytes (per stream) comes back through the files API instead of the exec answer, whose JSON
#: may grow up to six times over escaping and must stay under the API's 8 MB message limit.
INLINE_OUTPUT_BYTES = 1 << 20
#: The longest one waiting call stays in the capsule, in seconds.
WAIT_MAX_SEC = 60
#: How many times one wait is asked again on a network or gateway error (about 50 s in all with the pauses).
RETRY_ATTEMPTS = 8
#: Exit code of a command that timed out, as GNU ``timeout`` and most sandboxes report it.
TIMEOUT_EXIT_CODE = 124

_HEADER = "capsulate-job"
_JOB_PREFIX = "/tmp/capsulate-job-"
#: Reads a file past its first files call: prints its size, stops there when it is over the limit ($5, empty for
#: none), else cuts the rest (from byte $4 on) into parts of $3 bytes named 0, 1, 2 ... in the folder $2.
_CUT_SCRIPT = (
    'f=$1 d=$2 n=$3 o=$4 l=$5; s=$(wc -c < "$f") || exit 1; s=$((s + 0)); echo "$s"; '
    '[ -z "$l" ] || [ "$s" -le "$l" ] || exit 0; mkdir -p -- "$d" || exit 1; i=0; '
    'while [ "$o" -lt "$s" ]; do tail -c +"$((o + 1))" -- "$f" | head -c "$n" > "$d/$i" || exit 1; '
    "i=$((i + 1)); o=$((o + n)); done"
)

# The command's runner, written into the job folder. argv: timeout, workdir, make it (1/0), user, merge stderr (1/0),
# then the command. Runs as the exec user (root on a headless capsule); another user through runuser or sudo. The
# wrappers put in front of the command (runuser, sudo, timeout) are found on a fixed system PATH and run by absolute
# path, never through a PATH the command's own environment could change; the command keeps its PATH.
_RUN = """t=$1 d=$2 mk=$3 u=$4 mg=$5; shift 5
[ "$mg" = 1 ] && exec 2>&1
sys() { (PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin; command -v "$1"); }
if [ -n "$d" ]; then
  if [ "$mk" = 1 ] && [ ! -d "$d" ]; then
    mkdir -p -- "$d" 2>/dev/null || { sudo -n mkdir -p -- "$d" && sudo -n chown "$(id -u):$(id -g)" -- "$d"; }
  fi
  cd "$d" || exit 1
fi
if [ -n "$u" ] && [ "$u" != "$(id -un)" ]; then
  if [ "$(id -u)" = 0 ]; then set -- "$(sys runuser)" -u "$u" -- "$@"; else set -- "$(sys sudo)" -n -u "$u" -- "$@"; fi
fi
if [ "$t" -gt 0 ] && w=$(sys timeout); then exec "$w" -k 5 "$t" "$@"; fi
exec "$@"
"""

# The job script: argv `start <job> <wait> <cap> <keep> <timeout> <workdir> <mk> <user> <merge> <stdin> <command...>`,
# `poll <job> <wait> <cap> <keep>` or `stop <job> <cap> <keep>`. The first stdout line is a header; the command's
# stdout follows (its last <cap> bytes), its stderr goes to stderr. With <keep> 1, a stream longer than <cap> is not
# printed: the job folder stays for the caller to read it through the files API and remove. Otherwise the folder goes
# once its answer is printed and leaves the tombstone <job>.end (the exit code), so a start asked again reports
# "spent" instead of running the command a second time.
_JOB = """m=$1 j=$2; shift 2
h=%(h)s
n0() { v=$(wc -c < "$1" 2>/dev/null); echo $((${v:-0} + 0)); }
fin() {
  o=$(n0 "$j/out"); e=0; [ -f "$j/err" ] && e=$(n0 "$j/err")
  s=$(($(date +%%s) - $(cat "$j/t0" 2>/dev/null || date +%%s)))
  r=; [ "$1" = done ] && r=$(cat "$j/rc")
  if [ "$1" = done ]; then echo "$h:done:$r:$o:$e:$s:$(id -u)"; else echo "$h:$1:$o:$e:$s:$(id -u)"; fi
  k=0
  if [ "$o" -le "$2" ]; then cat "$j/out"; elif [ "$3" = 1 ]; then k=1; else tail -c "$2" "$j/out"; fi
  if [ -f "$j/err" ]; then
    if [ "$e" -le "$2" ]; then cat "$j/err" >&2; elif [ "$3" = 1 ]; then k=1; else tail -c "$2" "$j/err" >&2; fi
  fi
  [ "$k" = 1 ] || { echo "$r" > "$j.end"; rm -rf "$j"; }
}
alive() { [ -f "$j/pid" ] && kill -0 "$(cat "$j/pid")" 2>/dev/null; }
wait_for() {
  n=$(($1 * 5))
  while [ ! -f "$j/rc" ] && [ "$n" -gt 0 ]; do
    [ -d "$j" ] || break
    if [ -f "$j/pid" ] && ! alive; then sleep 0.2; break; fi
    sleep 0.2; n=$((n - 1))
  done
}
report() {
  if [ -f "$j/rc" ]; then fin done "$1" "$2"
  elif [ ! -d "$j" ] && [ -f "$j.end" ]; then echo "$h:spent:$(cat "$j.end")"
  elif [ ! -d "$j" ]; then echo "$h:gone"
  elif [ -f "$j/pid" ] && ! alive; then fin lost "$1" "$2"
  else echo "$h:running"; fi
}
take() { cat -- "$1" 2>/dev/null || sudo -n cat -- "$1"; rm -f -- "$1" 2>/dev/null || sudo -n rm -f -- "$1"; }
case $m in
start)
  w=$1 c=$2 b=$3 t=$4 d=$5 mk=$6 u=$7 mg=$8 i=$9; shift 9
  find /tmp -maxdepth 1 -name "$h-*" -user "$(id -u)" -mmin +1440 -exec rm -rf {} + 2>/dev/null
  um=$(umask); umask 077
  if [ -d "$j" ] || [ -f "$j.end" ]; then wait_for "$w"; report "$c" "$b"; exit 0; fi
  mkdir "$j" 2>/dev/null || { [ -d "$j" ] || { echo "$h:nodir"; exit 0; }; wait_for "$w"; report "$c" "$b"; exit 0; }
  date +%%s > "$j/t0"
  case $i in
    1) base64 -d > "$j/in" ;;
    2) take "$j.in" > "$j/in" ;;
    *) : > "$j/in" ;;
  esac
  cat > "$j/run" <<'CAPSULATE_RUN'
%(run)sCAPSULATE_RUN
  case $1 in
    @staged) take "$j.cmd" > "$j/cmd"; set -- /bin/sh "$j/cmd" ;;
    @script) take "$j.sh" > "$j/cmd"; f=; [ "$2" = 1 ] && f=-l
      set -- /bin/sh -c 'command -v bash >/dev/null 2>&1 && exec bash $1 "$0"; exec sh $1 "$0"' "$j/cmd" "$f" ;;
  esac
  [ -z "$u" ] || { chmod 711 "$j"; [ ! -f "$j/cmd" ] || chmod 644 "$j/cmd"; }
  S=; command -v setsid >/dev/null 2>&1 && S=setsid
  L='j=$1 um=$2; shift 2; echo $$ > "$j/pid"; (umask "$um"; exec /bin/sh "$j/run" "$@"); echo $? > "$j/rc.tmp"; mv "$j/rc.tmp" "$j/rc"'
  if [ "$mg" = 1 ]; then
    $S /bin/sh -c "$L" sh "$j" "$um" "$t" "$d" "$mk" "$u" "$mg" "$@" < "$j/in" > "$j/out" 2>&1 &
  else
    $S /bin/sh -c "$L" sh "$j" "$um" "$t" "$d" "$mk" "$u" "$mg" "$@" < "$j/in" > "$j/out" 2> "$j/err" &
  fi
  wait_for "$w"; report "$c" "$b" ;;
poll) wait_for "$1"; report "$2" "$3" ;;
stop)
  if [ -f "$j/rc" ]; then fin done "$1" "$2"; exit 0; fi
  if [ -f "$j/pid" ]; then
    p=$(cat "$j/pid")
    pkill -KILL -s "$p" 2>/dev/null || kill -KILL -- "-$p" 2>/dev/null || kill -KILL "$p" 2>/dev/null
  fi
  sleep 0.3
  if [ -d "$j" ]; then fin stopped "$1" "$2"; else report "$1" "$2"; fi ;;
esac
""" % {"h": _HEADER, "run": _RUN}

_HEAD = re.compile(
    rf"^{_HEADER}:(?:(running|gone|nodir)|done:(-?\d+):(\d+):(\d+):(\d+):(\d+)|(lost|stopped):(\d+):(\d+):(\d+):(\d+)|spent:(-?\d*))$"
)


class CommandError(Exception):
    """The capsule could not run or follow a command (not the command's own failure, which is its exit code)."""


class AnswerLost(CommandError):
    """The command ran to its end in the capsule, but the network lost the answer that carried its output. It is not
    run again: ``exit_code`` is its exit code (None when it ended without one)."""

    def __init__(self, message: str, exit_code: int | None) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass
class Result:
    """A finished command. ``exit_code`` is None when it ended without one (killed, or the job was lost)."""

    stdout: str
    stderr: str
    exit_code: int | None
    timed_out: bool = False
    cancelled: bool = False
    #: True when stdout or stderr was cut to its last ``max_output`` bytes.
    truncated: bool = False
    elapsed_sec: int = 0
    #: The uid the command's runner ran as (the capsule's exec user).
    uid: int | None = None


@dataclass
class _Answer:
    state: str
    stdout: str = ""
    stderr: str = ""
    code: int | None = None
    out_bytes: int = 0
    err_bytes: int = 0
    elapsed: int = 0
    uid: int | None = None


def _read_answer(res: Mapping[str, Any]) -> _Answer:
    out = str(res.get("stdout") or "")
    err = str(res.get("stderr") or "")
    head, _, rest = out.partition("\n")
    m = _HEAD.match(head.strip())
    if not m:
        return _Answer("other", out, err)
    if m.group(1):
        return _Answer(m.group(1), rest, err)
    if m.group(12) is not None:
        return _Answer("spent", rest, err, int(m.group(12)) if m.group(12) else None)
    if m.group(2) is not None:
        return _Answer("done", rest, err, int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)), int(m.group(6)))
    return _Answer(m.group(7), rest, err, None, int(m.group(8)), int(m.group(9)), int(m.group(10)), int(m.group(11)))


def transient(e: BaseException) -> bool:
    """A network error, a gateway, the API's 502 when the node did not answer, or the edge's plain-text 404 while a
    deploy swaps containers: worth asking a wait again for."""
    if not isinstance(e, CapsulateError):
        return False
    s = e.status
    if s in (0, 502, 503, 504) or 520 <= s <= 524:
        return True
    return s == 404 and isinstance(e.body, str) and re.match(r"^404 page not found\s*$", e.body) is not None


def capsule_ended(e: BaseException) -> bool:
    """The API says the capsule is gone: unknown (404), or ended or past its time limit (409)."""
    if not isinstance(e, CapsulateError) or transient(e):
        return False
    if e.status == 404:
        return True
    return e.status == 409 and re.search(r"has ended|time limit", str(e.body or "")) is not None


def shell_argv(command: str, *, login: bool = True) -> list[str]:
    """Run a shell command line with bash (sh when the image has no bash), as a login shell by default."""
    flag = "-lc" if login else "-c"
    return ["/bin/sh", "-c", f'command -v bash >/dev/null 2>&1 && exec bash {flag} "$1"; exec sh {flag} "$1"', "sh", command]


def env_argv(env: Mapping[str, str] | None, argv: Sequence[str]) -> list[str]:
    """``argv`` with variables set for it (through ``env``)."""
    if not env:
        return list(argv)
    for k in env:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            raise ValueError(f"invalid environment variable name: {k!r}")
    return ["/usr/bin/env", "--", *(f"{k}={v}" for k, v in env.items()), *argv]


class Shell:
    """Runs commands and moves files in one capsule. Thread safe: each command is its own job."""

    def __init__(
        self,
        capsule: Capsule,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.capsule = capsule
        self._sleep = sleep
        self._clock = clock
        #: The capsule's exec user, learnt from the first command (0 is root).
        self.uid: int | None = None

    # ---- commands ----

    def run(
        self,
        argv: Sequence[str] | None = None,
        *,
        script: str | None = None,
        login: bool = True,
        timeout: int = 0,
        cwd: str | None = None,
        make_cwd: bool = False,
        user: str | None = None,
        stdin: bytes | str | None = None,
        merge_stderr: bool = False,
        max_output: int = 1 << 20,
        cancel: threading.Event | None = None,
        cancel_poll_sec: int = 2,
        grace_sec: float = 20.0,
    ) -> Result:
        """Run ``argv``, or a shell ``script`` (bash, else sh; a login shell unless ``login`` is False), and wait for
        it. ``timeout`` is in seconds (0: none). ``cancel`` set while it runs kills it within about ``cancel_poll_sec``
        seconds: with a ``cancel``, no call waits in the capsule longer than that."""
        if (argv is None) == (script is None):
            raise ValueError("give argv or script, not both")
        job = _JOB_PREFIX + uuid.uuid4().hex[:20]
        if script is not None:
            encoded_script = script.encode("utf-8", "surrogateescape")
            if len(encoded_script) > INLINE_MAX_BYTES:
                self.write(job + ".sh", encoded_script, mode="0600")
                argv = ["@script", "1" if login else "0"]
            else:
                argv = shell_argv(script, login=login)
        argv = [str(a) for a in (argv or [])]
        if not argv:
            raise ValueError("argv is empty")
        if timeout < 0:
            raise ValueError("timeout must not be negative")
        data = stdin.encode("utf-8", "surrogateescape") if isinstance(stdin, str) else stdin
        stdin_mode, exec_stdin = "0", None
        if data:
            encoded = base64.b64encode(data).decode("ascii")
            if len(encoded) <= INLINE_MAX_BYTES:
                stdin_mode, exec_stdin = "1", encoded
            else:
                self.write(job + ".in", data, mode="0600")
                stdin_mode = "2"
        if argv[0] != "@script" and sum(len(a.encode("utf-8", "surrogateescape")) + 1 for a in argv) > INLINE_MAX_BYTES:
            self.write(
                job + ".cmd", ("exec " + " ".join(shlex.quote(a) for a in argv) + "\n").encode("utf-8", "surrogateescape"), mode="0600"
            )
            argv = ["@staged"]
        cap = max(1, int(max_output))
        inline = min(cap, INLINE_OUTPUT_BYTES)
        keep = "1" if cap > inline else "0"
        t0 = self._clock()
        wait = WAIT_MAX_SEC if timeout == 0 else min(WAIT_MAX_SEC, timeout + 8)
        if cancel is not None:
            wait = min(wait, max(1, cancel_poll_sec))
        start = [
            "/bin/sh",
            "-c",
            _JOB,
            _HEADER,
            "start",
            job,
            str(wait),
            str(inline),
            keep,
            str(timeout),
            cwd or "",
            "1" if make_cwd else "0",
            user or "",
            "1" if merge_stderr else "0",
            stdin_mode,
            *argv,
        ]
        answer = self._start(start, exec_stdin, job, wait, inline, keep)
        cancelled = timed_out = False
        while answer.state == "running":
            if cancel is not None and cancel.is_set():
                cancelled = True
            elif timeout > 0 and self._clock() - t0 > timeout + grace_sec:
                timed_out = True
            if cancelled or timed_out:
                answer = self._call(["/bin/sh", "-c", _JOB, _HEADER, "stop", job, str(inline), keep], 30)
                break
            left = WAIT_MAX_SEC if timeout == 0 else max(1, int(timeout + grace_sec - (self._clock() - t0)) + 1)
            step = min(WAIT_MAX_SEC, left)
            if cancel is not None:
                step = min(step, max(1, cancel_poll_sec))
            answer = self._call(["/bin/sh", "-c", _JOB, _HEADER, "poll", job, str(step), str(inline), keep], step)
        if answer.state == "spent":
            raise AnswerLost(
                f"capsule {self.capsule.id}: the command ran (exit code {answer.code}), but the network lost its answer and "
                "output; it was not run again",
                answer.code,
            )
        if answer.state in ("gone", "other", "nodir"):
            raise CommandError(self._lost_text(answer, job))
        if answer.uid is not None:
            self.uid = answer.uid
        stdout, stderr = answer.stdout, answer.stderr
        if keep == "1" and (answer.out_bytes > inline or answer.err_bytes > inline):
            try:
                if answer.out_bytes > inline:
                    stdout = self._kept(job + "/out", answer.out_bytes, cap)
                if answer.err_bytes > inline:
                    stderr = self._kept(job + "/err", answer.err_bytes, cap)
            finally:
                self._remove(job)
        code = answer.code
        if code is not None and timeout > 0 and code in (TIMEOUT_EXIT_CODE, 137) and answer.elapsed >= timeout - 1:
            timed_out = True
        return Result(
            stdout=stdout,
            stderr=stderr,
            exit_code=None if (timed_out or cancelled) else code,
            timed_out=timed_out,
            cancelled=cancelled,
            truncated=answer.out_bytes > cap or answer.err_bytes > cap,
            elapsed_sec=answer.elapsed,
            uid=answer.uid,
        )

    def _lost_text(self, a: _Answer, job: str) -> str:
        if a.state == "nodir":
            return f"capsule {self.capsule.id}: could not create the job folder {job} (is /tmp writable?)"
        if a.state == "gone":
            return f"capsule {self.capsule.id}: the command's job folder {job} is gone (did the capsule restart?)"
        detail = (a.stdout + a.stderr).strip()[:500]
        return f"capsule {self.capsule.id} did not run the job script (no POSIX shell?): {detail or 'no output'}"

    def _exec(self, argv: list[str], timeout_sec: int, stdin: str | None = None) -> _Answer:
        return _read_answer(self.capsule.exec(argv, stdin=stdin, timeout_sec=timeout_sec))

    def _kept(self, path: str, size: int, cap: int) -> str:
        """A stream the job script left in its folder, read through the files API (its last ``cap`` bytes)."""
        if size > cap:
            cut = self.run(["/bin/sh", "-c", 'tail -c "$2" -- "$1" > "$1.t" && mv -f -- "$1.t" "$1"', "sh", path, str(cap)], timeout=600)
            if cut.exit_code != 0:
                raise CommandError(f"could not read the output in {path}: {(cut.stdout + cut.stderr).strip()[:300]}")
        return self.read(path).decode("utf-8", "replace")

    def _remove(self, path: str) -> None:
        try:
            self.run(["rm", "-rf", "--", path], timeout=60)
        except (CapsulateError, CommandError):
            pass

    def _start(self, argv: list[str], stdin: str | None, job: str, wait: int, cap: int, keep: str) -> _Answer:
        try:
            return self._exec(argv, wait + 25, stdin)
        except CapsulateError as e:
            if not transient(e):
                raise
            # The start may or may not have reached the capsule: ask before anything runs a second time. A job that
            # started answers running or done, one that finished meanwhile answers spent (its tombstone); only "gone"
            # (never started) starts it, and a start that reaches a job already there reports on it instead.
            first = e
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            self._sleep(min(2.0 * attempt, 10.0))
            try:
                probe = self._exec(["/bin/sh", "-c", _JOB, _HEADER, "poll", job, "0", str(cap), keep], 20)
            except CapsulateError as p:
                if not transient(p):
                    raise
                continue
            if probe.state != "gone":
                return probe
            try:
                return self._exec(argv, wait + 25, stdin)
            except CapsulateError as again:
                if not transient(again):
                    raise
                first = again
        raise first

    def _call(self, argv: list[str], wait: int) -> _Answer:
        """One wait or stop in the capsule, asked again on a transient error (the command runs on meanwhile)."""
        attempt = 1
        while True:
            try:
                return self._exec(argv, wait + 25)
            except CapsulateError as e:
                if not transient(e) or attempt >= RETRY_ATTEMPTS:
                    raise
                self._sleep(min(2.0 * attempt, 10.0))
                attempt += 1

    # ---- files ----

    def write(self, path: str, data: bytes, *, mode: str | None = None) -> None:
        """Write a file (parent folders are made). Larger than one files call: written in parts, then joined."""
        if not data:
            # The files API refuses empty content (400 "contentB64 is required"): a command makes the empty file.
            script = 'mkdir -p -- "$(dirname -- "$1")" && : > "$1" && chmod "$2" -- "$1"'
            res = self.run(["/bin/sh", "-c", script, "sh", path, mode or "0644"], timeout=60)
            if res.exit_code != 0:
                raise CommandError(f"could not create {path}: {(res.stdout + res.stderr).strip()[:300]}")
            return
        if len(data) <= FILE_WRITE_PART_BYTES:
            self.capsule.write_file(path, data, mode=mode)
            return
        parts: list[str] = []
        joined = False
        try:
            for i in range(0, len(data), FILE_WRITE_PART_BYTES):
                part = f"{path}.capsulate-part-{len(parts):04d}"
                self.capsule.write_file(part, data[i : i + FILE_WRITE_PART_BYTES], mode="0600")
                parts.append(part)
            script = 'f=$1 m=$2; shift 2; cat -- "$@" > "$f" && rm -f -- "$@" && { [ -z "$m" ] || chmod "$m" -- "$f"; }'
            res = self.run(["/bin/sh", "-c", script, "sh", path, mode or "", *parts], timeout=600)
            if res.exit_code != 0:
                raise CommandError(f"could not join the parts of {path}: {(res.stdout + res.stderr).strip()[:300]}")
            joined = True
        finally:
            if parts and not joined:
                try:
                    self.run(["rm", "-f", "--", *parts], timeout=60)
                except (CapsulateError, CommandError):
                    pass

    def read(self, path: str, *, limit: int | None = None) -> bytes:
        """Read a file whole (at most ``limit`` bytes: more raises ``FileTooLarge``). Larger than one files call: the
        first call brings the first part, one command cuts the rest into parts in the capsule, and they are read part
        by part."""
        res = self.capsule.read_file(path, max_bytes=FILE_READ_PART_BYTES)
        data = base64.b64decode(res.get("contentB64") or "")
        if not res.get("truncated"):
            if limit is not None and len(data) > limit:
                raise FileTooLarge(path, len(data), limit)
            return data
        folder = _JOB_PREFIX + uuid.uuid4().hex[:20] + ".parts"
        clean = True
        try:
            cut = self.run(
                [
                    "/bin/sh",
                    "-c",
                    _CUT_SCRIPT,
                    "sh",
                    path,
                    folder,
                    str(FILE_READ_PART_BYTES),
                    str(len(data)),
                    "" if limit is None else str(limit),
                ],
                timeout=600,
            )
            said = cut.stdout.split()
            if cut.exit_code != 0 or not said or not said[0].isdigit():
                raise CommandError(f"could not read {path}: {(cut.stdout + cut.stderr).strip()[:300]}")
            size = int(said[0])
            if limit is not None and size > limit:
                clean = False  # the script stopped before it cut anything
                raise FileTooLarge(path, size, limit)
            out = bytearray(data)
            for i in range(-(-max(size - len(data), 0) // FILE_READ_PART_BYTES)):
                part = self.capsule.read_file(f"{folder}/{i}", max_bytes=FILE_READ_PART_BYTES)
                out += base64.b64decode(part.get("contentB64") or "")
            if len(out) != size:
                raise CommandError(f"{path} changed while it was read ({len(out)} of {size} bytes)")
            return bytes(out)
        finally:
            if clean:
                try:
                    self.run(["rm", "-rf", "--", folder], timeout=60)
                except (CapsulateError, CommandError):
                    pass

    def classify(self, paths: Sequence[str]) -> list[str]:
        """For each path, as the exec user: ``dir``, ``missing``, ``unreadable``, ``unwritable_parent`` or ``ok``."""
        script = (
            'for p; do if [ -d "$p" ]; then echo dir; elif [ -e "$p" ] && [ ! -r "$p" ]; then echo unreadable; '
            'elif [ -e "$p" ]; then echo ok; else q=$(dirname -- "$p"); while [ ! -e "$q" ]; do q=$(dirname -- "$q"); done; '
            'if [ -d "$q" ] && [ ! -w "$q" ]; then echo unwritable_parent; else echo missing; fi; fi; done'
        )
        res = self.run(["/bin/sh", "-c", script, "sh", *paths], timeout=60)
        kinds = res.stdout.split()
        return kinds if len(kinds) == len(paths) else ["unknown"] * len(paths)


class FileTooLarge(Exception):
    def __init__(self, path: str, size: int, limit: int) -> None:
        super().__init__(f"{path} is {size} bytes, over the {limit} byte limit")
        self.path, self.size, self.limit = path, size, limit
