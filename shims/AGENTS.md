# shims

- Before you add a side effect or a lookup to a shim, find every other wrapper of the same
  binary and every caller that already does what you add: a lock can collide with theirs, and a
  lookup can find a wrapper that hands the call back to the shim, which then loops.
- A test that runs a shim, jj or an editor starts it with `BoundedTestCase.launch`
  (`tests/bounded_launch.py`), in a cgroup with a task limit and a timeout, so a shim that finds
  itself fails the case instead of forking without end on a machine other sessions share. Most
  shim tests call `subprocess.run`; do not copy that in a new one.
- `launch` gives each case a session of its own with no controlling terminal and, when it gets no
  input, stdin /dev/null, as `ssh host cmd` does. The one exception is a case that needs a pty (a
  person's shell, a tmux pane, or a pty on stdin): it runs with `run_with_tty` or
  `run_without_tty(pty_on_stdin=True)` (`tests/stdin_cases.py`), which have no cgroup or task
  limit, so give it a timeout. A person's case drops `SSH_CONNECTION`; one that commits brings its
  own HOME, git config and author.

Where this file and the code disagree, the code is right: follow the code and correct this file.
