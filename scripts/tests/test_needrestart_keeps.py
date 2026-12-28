#!/usr/bin/env python3
"""installers/lib.sh ensure_needrestart_keeps: needrestart lists a service after an upgrade and
restarts none.

On 2026-12-24 needrestart, run by unattended-upgrades after a libc6 update, restarted sysbox and
containerd under 43 running agent boxes on sami-devbox, and `docker exec` into every one of them
failed from 06:56Z. installers/sysbox.sh calls this step for both.

Technique: INSTALL_ROOT holds /etc/needrestart, usr/sbin/needrestart and the systemd unit
directories; a fake sudo logs each call and runs its command as the test user. The check runs the
installed needrestart's own code as far as it reads its configuration, so each test's
needrestart.conf loads the conf.d of its INSTALL_ROOT, as the real one loads
/etc/needrestart/conf.d, and its usr/sbin/needrestart is NEEDRESTART_HEAD, or a copy of this
machine's /usr/sbin/needrestart where a test says so.
"""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import final

LIB = Path(__file__).resolve().parents[2] / "installers" / "lib.sh"
SYSTEM_CONF = Path("/etc/needrestart/needrestart.conf")
SYSTEM_NEEDRESTART = Path("/usr/sbin/needrestart")
WRITTEN = (
    "# Written by installers/lib.sh (ensure_needrestart_keeps): needrestart lists these services after an"
    + " upgrade and restarts none.\n"
    + "$nrconf{override_rc}{qr(^sysbox)} = 0;\n"
    + "$nrconf{override_rc}{qr(^containerd)} = 0;\n"
)
KEPT = "containerd.service: listed, not restarted; sysbox.service: listed, not restarted"
# needrestart.conf's own defaults that matter here, and its loader, word for word but for the path.
DEFAULTS = "$nrconf{override_rc} = {\n    qr(^dbus) => 0,\n    qr(^docker) => 0,\n};\n"
LOADER = """
# Read additional config snippets.
if(-d q(/etc/needrestart/conf.d)) {
      foreach my $fn (sort </etc/needrestart/conf.d/*.conf>) {
	      print STDERR "$LOGPREF eval $fn\\n" if($nrconf{verbosity} > 1);
	      eval do { local(@ARGV, $/) = $fn; <>};
	      die "Error parsing $fn: $@" if($@);
      }
}
"""
# /usr/sbin/needrestart of needrestart 3.6-7ubuntu4.6 from its start through the line where it
# evaluates its configuration, cut to the lines that set what the configuration can read: its
# defaults (lines 161-191), its options and the change Ubuntu makes for -m u (193-225), the debconf
# frontend (227-231) and its own evaluation (242-251). The helper runs that part of the installed
# needrestart; the tests that copy /usr/sbin/needrestart run the real one.
NEEDRESTART_HEAD = r"""#!/usr/bin/perl
use Getopt::Std;

use warnings;
use strict;

my $LOGPREF = '[main]';

sub HELP_MESSAGE {
    print "Usage: needrestart [-vn] [-c <cfg>] [-r <mode>] [-f <fe>] [-u <ui>] [-bkl]\n";
}

our %nrconf = (
    verbosity => 1,
    hook_d => '/etc/needrestart/hook.d',
    notify_d => '/etc/needrestart/notify.d',
    restart_d => '/etc/needrestart/restart.d',
    sendnotify => 1,
    restart => 'i',
    defno => 0,
    ui_mode => 'a',
    systemctl_combine => 0,
    blacklist => [],
    blacklist_interp => [],
    blacklist_rc => [],
    blacklist_mappings => [],
    override_rc => {},
    override_cont => {},
    skip_mapfiles => -1,
    interpscan => 1,
    kernelhints => 1,
    kernelfilter => qr(.),
    ucodehints => 1,
    has_pam_systemd => 1,
    tolerance => 2,
);

# backup ARGV (required for Debconf)
my @argv = @ARGV;

our $opt_c = '/etc/needrestart/needrestart.conf';
our $opt_v;
our $opt_r;
our $opt_n;
our $opt_m;
our $opt_b;
our $opt_f;
our $opt_k;
our $opt_l;
our $opt_p;
our $opt_q;
our $opt_t;
our $opt_u;
our $opt_w;
unless(getopts('c:vr:nm:bf:klpqt:u:w')) {
    HELP_MESSAGE;
    exit 1;
}

# Ubuntu: adjust the defaults when called through APT
if (defined($opt_m) and $opt_m eq 'u') {
    $nrconf{restart} = undef;
}

# restore ARGV
@ARGV = @argv;

die "ERROR: Could not read config file '$opt_c'!\n" unless(-r $opt_c || $opt_b);

# override debconf frontend
$ENV{DEBIAN_FRONTEND} = $opt_f if($opt_f);
my $debian_noninteractive = (exists($ENV{DEBIAN_FRONTEND}) && $ENV{DEBIAN_FRONTEND} eq 'noninteractive');

# slurp config file
print STDERR "$LOGPREF eval $opt_c\n" if($nrconf{verbosity} > 1);
eval do {
    local $/;
    open my $fh, $opt_c or die "ERROR: $!\n";
    my $cfg = <$fh>;
    close($fh);
    $cfg;
};
die "Error parsing $opt_c: $@" if($@);
"""
# The snippet DISK's proof of 93119a9a (NrProof2) put in conf.d: it restarts agent-clean.service in
# the run apt's hook makes, where needrestart has set its own `restart` default to undef.
DEFAULTS_SNIPPET = (
    "$nrconf{override_rc}{qr(^agent-clean\\.service)} = 1"
    + " if exists($nrconf{restart}) && !defined($nrconf{restart});\n"
)
# NrProof2's snippets on f77701d6 and ec779736: the real apt hook restarted agent-clean.service with
# each, since needrestart's own modules are loaded when it reads its configuration.
INTERNALS_SNIPPETS = (
    "$nrconf{override_rc}{qr(^agent-clean\\.service$)} = 1 if defined($NeedRestart::VERSION);\n",
    "$nrconf{override_rc}{qr(^agent-clean\\.service$)} = 1 if defined(NeedRestart->VERSION);\n",
)
SYSBOX_UNITS = ("sysbox.service", "sysbox-fs.service", "sysbox-mgr.service", "containerd.service")


def run_in_own_group(args: list[str], env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run ARGS in a session of their own. Past TIMEOUT seconds, kill the whole group, so a child
    blocked opening a FIFO does not outlive the test, and return code -9 with "timed out" on stderr."""
    proc = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        return subprocess.CompletedProcess(args, -9, out, f"{err}\n(timed out after {timeout} s)")
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


@final
class Machine:
    """A temporary INSTALL_ROOT with /etc/needrestart, and a PATH whose sudo is a fake."""

    def __init__(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.etc = self.root / "etc" / "needrestart"
        self.etc.mkdir(parents=True)
        self.conf = self.etc / "conf.d" / "50-sysbox.conf"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        sudo = self.bin_dir / "sudo"
        _ = sudo.write_text('#!/bin/bash\necho "sudo $*" >>"${0%/*}/sudo.log"\n[[ "${1:-}" == -n ]] && shift\nexec "$@"\n')
        sudo.chmod(sudo.stat().st_mode | stat.S_IEXEC)
        self.path = f"{self.bin_dir}:/usr/bin:/bin"

    def sudo_calls(self) -> list[str]:
        log = self.bin_dir / "sudo.log"
        return log.read_text().splitlines() if log.exists() else []

    def close(self) -> None:
        self.temp_dir.cleanup()

    def needrestart_conf(self, text: str = DEFAULTS + LOADER, program: str = NEEDRESTART_HEAD) -> None:
        conf_d = str(self.etc / "conf.d")
        _ = (self.etc / "needrestart.conf").write_text(text.replace("/etc/needrestart/conf.d", conf_d))
        sbin = self.root / "usr" / "sbin"
        sbin.mkdir(parents=True, exist_ok=True)
        _ = (sbin / "needrestart").write_text(program)

    def snippet(self, name: str, text: str) -> None:
        self.conf.parent.mkdir(exist_ok=True)
        _ = (self.conf.parent / name).write_text(text)

    def units(self, *names: str) -> None:
        units = self.root / "lib" / "systemd" / "system"
        units.mkdir(parents=True, exist_ok=True)
        for name in names:
            _ = (units / name).write_text("[Service]\n")

    def keeps(self, *units: str, sudo_n: bool = False, timeout: float = 60, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run((), units, env, sudo_n, timeout)

    def checks(self, *units: str, timeout: float = 60, **env: str) -> subprocess.CompletedProcess[str]:
        return self.run(("--check",), units, env, False, timeout)

    def run(self, flags: tuple[str, ...], units: tuple[str, ...], env: dict[str, str], sudo_n: bool,
            timeout: float) -> subprocess.CompletedProcess[str]:
        # As sysbox.sh calls it: source lib.sh, then call it. With sudo_n, the caller opts in to
        # `sudo -n` after sourcing, as agent-clean-timer.sh does. The fake sudo writes as the test
        # user, so that is the owner a file the step wrote has.
        script = ('set -euo pipefail; source "$1"; if [[ "$2" == yes ]]; then SUDO_NONINTERACTIVE=yes; fi;'
                  + ' shift 2; ensure_needrestart_keeps "$@"')
        return run_in_own_group(
            ["bash", "-c", script, "t", str(LIB), "yes" if sudo_n else "no",
             *flags, "50-sysbox", *(units or ("sysbox", "containerd"))],
            {**os.environ, "INSTALL_ROOT": str(self.root), "INSTALL_OWNER": f"{os.getuid()}:{os.getgid()}",
             "PATH": self.path, **env},
            timeout,
        )


class EnsureNeedrestartKeeps(unittest.TestCase):
    def machine(self) -> Machine:
        machine = Machine()
        self.addCleanup(machine.close)
        return machine

    def test_check_writes_nothing_and_fails_unless_the_file_is_in_place(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        result = m.checks()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(f"ensure_needrestart_keeps: {m.conf} is missing;", result.stdout)
        # A file not in place fails the check at once: needrestart's configuration is not read.
        self.assertNotIn("restart", result.stderr)
        self.assertFalse(m.conf.exists())
        self.assertEqual(m.sudo_calls(), [])
        _ = m.keeps()
        written = m.sudo_calls()
        self.assertTrue(written)
        result = m.checks()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("in place already", result.stdout)
        self.assertIn(KEPT, result.stdout)
        # The right text with an unsafe mode, then a different text: each fails and stays as it is.
        m.conf.chmod(0o666)
        result = m.checks()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(f"ensure_needrestart_keeps: {m.conf} is not in place (regular file, ", result.stdout)
        self.assertNotIn("listed", result.stdout)
        self.assertEqual(stat.S_IMODE(m.conf.stat().st_mode), 0o666)
        m.conf.chmod(0o644)
        m.snippet("50-sysbox.conf", "$nrconf{override_rc}{qr(^sysbox)} = 1;\n")
        result = m.checks()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("it holds: $nrconf{override_rc}{qr(^sysbox)} = 1;", result.stdout)
        self.assertNotIn("restart in", result.stderr)
        self.assertEqual(m.conf.read_text(), "$nrconf{override_rc}{qr(^sysbox)} = 1;\n")
        self.assertEqual(m.sudo_calls(), written)

    def test_check_runs_no_configuration_once_the_file_is_not_in_place(self) -> None:
        # The cross-family review of 93119a9a (NrReview2): --check ran a mode-0666 file it had judged
        # unsafe, and its Perl wrote a marker.
        m = self.machine()
        m.needrestart_conf()
        marker = m.root / "marker"
        m.snippet("50-sysbox.conf", f'{{ open(my $fh, ">", "{marker}") or die; close($fh); }}\n')
        m.conf.chmod(0o666)
        result = m.checks()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("is not in place", result.stdout)
        self.assertFalse(marker.exists())

    def test_check_fails_when_a_later_snippet_restarts_a_unit_in_any_mode(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        _ = m.keeps()
        m.snippet("99-later.conf", "$nrconf{override_rc}{qr(^sysbox)} = 1 if defined $opt_m && $opt_m eq 'u';\n")
        result = m.checks()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sysbox.service: would restart in -m u ((?^:^sysbox))", result.stderr)
        self.assertEqual(sorted(p.name for p in m.conf.parent.iterdir()), ["50-sysbox.conf", "99-later.conf"])

    def test_check_without_needrestart_passes_only_with_the_file_in_place(self) -> None:
        m = self.machine()
        result = m.checks()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("is missing", result.stdout)
        self.assertFalse(m.conf.exists())
        _ = m.keeps()
        result = m.checks()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("needrestart is not installed", result.stdout)

    def test_writes_the_file_once_and_needrestart_restarts_neither(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(m.conf.read_text(), WRITTEN)
        self.assertEqual(stat.S_IMODE(m.conf.stat().st_mode), 0o644)
        self.assertIn(f"wrote {m.conf}", result.stdout)
        self.assertIn(KEPT, result.stdout)
        before = m.conf.stat()
        again = m.keeps()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("in place already", again.stdout)
        after = m.conf.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_every_installed_unit_the_rule_covers_is_checked(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        m.units(*SYSBOX_UNITS)
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        for unit in SYSBOX_UNITS:
            self.assertIn(f"{unit}: listed, not restarted", result.stdout)
        # Another snippet, read after ours, turns sysbox-fs's restart back on: needrestart takes the
        # first match in Perl's hash order, so this is a coin toss, and the step must fail.
        m.snippet("99-later.conf", "$nrconf{override_rc}{qr(^sysbox-fs\\.service$)} = 1;\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sysbox-fs.service: would restart in plain ((?^:^sysbox-fs\\.service$))", result.stderr)

    def test_a_full_unit_name_covers_that_unit_alone(self) -> None:
        # NrReview2: qr(^agent-clean\.service) also matched agent-clean.service-shadow.service.
        m = self.machine()
        m.needrestart_conf()
        m.units("agent-clean.service", "agent-clean.service-shadow.service")
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("\n$nrconf{override_rc}{qr(^agent-clean\\.service$)} = 0;\n", m.conf.read_text())
        self.assertTrue(result.stdout.endswith("\nensure_needrestart_keeps: agent-clean.service: listed, not restarted\n"),
                        result.stdout)

    def test_a_snippet_sees_needrestarts_own_arguments(self) -> None:
        # needrestart puts its own arguments back in @ARGV before it reads its configuration: `-m u`
        # from apt's hook, none for a plain run. The units the check reads must not be among them.
        m = self.machine()
        m.needrestart_conf()
        m.snippet("99-later.conf", "$nrconf{override_rc}{qr(^sysbox)} = 1 if grep { $_ eq '-m' } @ARGV;\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sysbox.service: would restart in -m a ((?^:^sysbox)), -m e ((?^:^sysbox)),"
                      + " -m u ((?^:^sysbox))", result.stderr)
        m.snippet("99-later.conf", "$nrconf{override_rc}{qr(^sysbox)} = 1 unless @ARGV;\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sysbox.service: would restart in plain ((?^:^sysbox))\n", result.stderr)

    def test_a_snippet_sees_needrestarts_own_defaults(self) -> None:
        # NrProof2: for -m u needrestart sets its `restart` default to undef before it reads its
        # configuration; the check seeded no defaults and passed what the real apt hook restarted.
        m = self.machine()
        m.needrestart_conf()
        m.snippet("99-proof.conf", DEFAULTS_SNIPPET)
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("agent-clean.service: would restart in -m u ((?^:^agent-clean\\.service))", result.stderr)
        self.assertNotIn("plain (", result.stderr)

    def test_a_snippet_sees_unattended_upgrades_environment(self) -> None:
        # NrReview2: unattended-upgrade sets DEBIAN_FRONTEND=noninteractive (/usr/bin/unattended-upgrade
        # line 2456) before apt runs the hook; a person's apt run has it unset. The caller's own value
        # is not used.
        m = self.machine()
        m.needrestart_conf()
        m.snippet("99-later.conf", '$nrconf{override_rc}{qr(^agent-clean\\.service)} = 1'
                  + ' if ($ENV{DEBIAN_FRONTEND} // "") eq "noninteractive";\n')
        result = m.keeps("agent-clean.service", DEBIAN_FRONTEND="noninteractive")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(": agent-clean.service: would restart in -m u under unattended-upgrade"
                      + " ((?^:^agent-clean\\.service))\n", result.stderr)

    def test_a_unit_needrestart_blacklists_is_said_to_be_neither_listed_nor_restarted(self) -> None:
        # NrProof2: needrestart drops a unit blacklist_rc matches before it reads override_rc, and
        # lists nothing for it.
        m = self.machine()
        m.needrestart_conf()
        m.snippet("99-later.conf", "push @{$nrconf{blacklist_rc}}, qr(^agent-clean\\.service$);\n")
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent-clean.service: not listed (blacklist_rc), not restarted\n", result.stdout)
        m.snippet("99-later.conf", "push @{$nrconf{blacklist_rc}}, qr(^agent-clean) if defined $opt_m && $opt_m eq 'u';\n")
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent-clean.service: not restarted: listed in plain, -m a, -m e and not listed (blacklist_rc)"
                      + " in -m u, -m u under unattended-upgrade\n", result.stdout)

    def test_a_module_needrestart_cannot_load_fails_the_step(self) -> None:
        # needrestart's own modules load as needrestart loads them; one that cannot load fails the
        # check, as it fails needrestart.
        m = self.machine()
        m.needrestart_conf(program=NEEDRESTART_HEAD.replace("use Getopt::Std;\n", "use Getopt::Std;\nuse NeedRestart::NoSuchModule;\n"))
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Can't locate NeedRestart/NoSuchModule.pm", result.stderr)

    def test_a_conf_d_entry_that_blocks_fails_the_step_in_time(self) -> None:
        # NrReview2 on f77701d6: needrestart's loader opens every conf.d/*.conf, and a FIFO there
        # blocks it; the check gives each run ENSURE_NEEDRESTART_KEEPS_SECONDS (60 unless a test sets
        # it) and fails when one takes longer.
        m = self.machine()
        m.needrestart_conf()
        m.conf.parent.mkdir()
        os.mkfifo(m.conf.parent / "99-fifo.conf")
        result = m.keeps(timeout=30, ENSURE_NEEDRESTART_KEEPS_SECONDS="2")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("did not finish evaluating its configuration in the plain run within 2 s", result.stderr)
        self.assertEqual(m.conf.read_text(), WRITTEN)

    def test_a_run_that_dies_says_how(self) -> None:
        # CI run 52238083682 on 2026-12-28: a run failed with nothing on stderr (runs reproduced here
        # that fail so die by SIGSEGV), and the step said only "could not evaluate its configuration
        # in the plain run:  at -e line 97", with no exit status or signal.
        m = self.machine()
        m.needrestart_conf()
        for snippet, how in (('kill "KILL", $$;\n', "Perl was killed by signal 9 (SIGKILL); it printed nothing on stderr"),
                             ("exit 3;\n", "it exited with status 3; it printed nothing on stderr"),
                             ('print STDERR "first\\nsecond\\n"; exit 4;\n', "it exited with status 4; its stderr: first; second"),
                             ('print STDERR " \\n"; exit 5;\n', "it exited with status 5; it printed only white space on stderr"),
                             ('print STDERR "log\\n"; kill "KILL", $$;\n', "Perl was killed by signal 9 (SIGKILL); its stderr: log")):
            m.snippet("99-later.conf", snippet)
            result = m.keeps()
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn(f"could not evaluate its configuration in the plain run: {how}\n", result.stderr)

    def test_a_snippet_that_names_a_variable_of_needrestarts_gets_its_verdict_every_time(self) -> None:
        # CI on 2026-12-25 (run 51784059100, "corrupted double-linked list") and 2026-12-28 (run
        # 52238083682, nothing on stderr): a snippet that names $opt_m or $debian_noninteractive,
        # which needrestart.conf's own code does not, makes Perl add the name to the pad of the eval
        # running needrestart.conf while its loader's foreach points into that pad. The run then
        # wrote to freed memory. With one more snippet after it, every run here died by SIGSEGV
        # (Perl 5.38.2 and 5.40.1), and the step gave no verdict.
        m = self.machine()
        m.needrestart_conf()
        m.snippet("99-more.conf", "$nrconf{verbosity} = 1;\n")
        for snippet, runs in (("$nrconf{override_rc}{qr(^sysbox)} = 1 if defined $opt_m && $opt_m eq 'u';\n",
                               "-m u ((?^:^sysbox)), -m u under unattended-upgrade ((?^:^sysbox))"),
                              ("$nrconf{override_rc}{qr(^sysbox)} = 1 if $debian_noninteractive;\n",
                               "-m u under unattended-upgrade ((?^:^sysbox))")):
            m.snippet("99-later.conf", snippet)
            for _ in range(3):
                result = m.keeps()
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stderr,
                                 f"ensure_needrestart_keeps: cannot show that needrestart never restarts a unit {m.conf}"
                                 + f" names: containerd.service: listed, not restarted; sysbox.service: would restart in {runs}\n")

    def test_naming_needrestarts_variables_first_leaves_nothing_a_snippet_sees(self) -> None:
        # NrFlakeReview1 on 1257f352: the step's probes for those names (string evals, which fail
        # under strict for a name not in scope) called a $SIG{__DIE__} hook set before the
        # configuration (by a module or PERL5OPT), which needrestart's own run never calls; a snippet
        # that read what the hook counted then passed where needrestart restarts the unit.
        m = self.machine()
        m.needrestart_conf(program=NEEDRESTART_HEAD.replace(
            "# slurp config file\n",
            "$SIG{__DIE__} = sub { $main::died++ };\n$SIG{__WARN__} = sub { $main::warned++ };\n# slurp config file\n"))
        m.snippet("99-later.conf", "$nrconf{override_rc}{qr(^sysbox)} = 1 unless $main::died || $main::warned || $@;\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sysbox.service: would restart in plain ((?^:^sysbox)), -m a ((?^:^sysbox)), -m e ((?^:^sysbox)),"
                      + " -m u ((?^:^sysbox)), -m u under unattended-upgrade ((?^:^sysbox))\n", result.stderr)

    @unittest.skipIf(os.getuid() == 0, "root reads every file")
    def test_a_configuration_file_this_user_cannot_read_fails_the_step(self) -> None:
        # NrReview2 on 08be08b9: needrestart's loader skips a conf.d file it cannot open, with a
        # warning, and the check runs as the installing user, so a root-only snippet that restarts
        # the unit was skipped here and read by the real needrestart, which runs as root.
        m = self.machine()
        m.needrestart_conf()
        secret = m.conf.parent / "99-secret.conf"
        m.snippet("99-secret.conf", "$nrconf{override_rc}{qr(^agent-clean)} = 1;\n")
        secret.chmod(0)
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(f"{secret} cannot be read by this user; run this check as root, or review it by hand", result.stderr)

    def test_a_snippet_that_prints_does_not_hide_the_verdict(self) -> None:
        # NrProof2 on 08be08b9: output with no newline at its end ran into the check's own first line.
        m = self.machine()
        m.needrestart_conf()
        m.snippet("99-later.conf", 'print "x";\n')
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("agent-clean.service: listed, not restarted\n", result.stdout)

    def test_a_kept_configuration_without_needrestart_waits_for_it(self) -> None:
        # NrReview2 on f77701d6: a package removed without --purge keeps needrestart.conf; with no
        # /usr/sbin/needrestart the step failed where 93119a9a wrote the file and said it waits.
        m = self.machine()
        m.needrestart_conf()
        (m.root / "usr" / "sbin" / "needrestart").unlink()
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(m.conf.read_text(), WRITTEN)
        self.assertIn("needrestart is not installed", result.stdout)
        result = m.checks()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("needrestart is not installed", result.stdout)

    @unittest.skipUnless(SYSTEM_NEEDRESTART.is_file(), "this machine has no /usr/sbin/needrestart")
    def test_the_installed_needrestart_reads_its_configuration_as_the_check_does(self) -> None:
        m = self.machine()
        m.needrestart_conf(program=SYSTEM_NEEDRESTART.read_text())
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent-clean.service: listed, not restarted\n", result.stdout)
        m.snippet("99-proof.conf", DEFAULTS_SNIPPET)
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("agent-clean.service: would restart in -m u ((?^:^agent-clean\\.service))", result.stderr)
        # needrestart's own lexical, set from DEBIAN_FRONTEND before it reads its configuration.
        m.snippet("99-proof.conf", "$nrconf{override_rc}{qr(^agent-clean)} = 1 if $debian_noninteractive;\n")
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(": agent-clean.service: would restart in -m u under unattended-upgrade ((?^:^agent-clean))\n",
                      result.stderr)
        m.snippet("99-proof.conf", "push @{$nrconf{blacklist_rc}}, qr(^agent-clean\\.service$);\n")
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("agent-clean.service: not listed (blacklist_rc), not restarted\n", result.stdout)

    @unittest.skipUnless(SYSTEM_NEEDRESTART.is_file(), "this machine has no /usr/sbin/needrestart")
    def test_the_installed_needrestarts_modules_are_loaded_as_it_loads_them(self) -> None:
        # NrProof2 and NrReview2 on ec779736: with its modules loaded empty, the check passed
        # snippets that read them while the real apt hook restarted the unit; a scan for
        # NeedRestart:: then missed NeedRestart->VERSION and refused the packaged ui setting.
        m = self.machine()
        m.needrestart_conf(DEFAULTS + "$nrconf{ui} = 'NeedRestart::UI::stdio';\n" + LOADER, SYSTEM_NEEDRESTART.read_text())
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("agent-clean.service: listed, not restarted\n", result.stdout)
        m.snippet("99-proof.conf", "$nrconf{verbosity} = 1; # as NeedRestart::Utils reads it\n")
        result = m.keeps("agent-clean.service")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for snippet in INTERNALS_SNIPPETS:
            m.snippet("99-proof.conf", snippet)
            result = m.keeps("agent-clean.service")
            self.assertEqual(result.returncode, 1, snippet + result.stdout)
            self.assertIn("agent-clean.service: would restart in plain ((?^:^agent-clean\\.service$))", result.stderr)

    def test_every_mode_needrestart_runs_in_is_checked(self) -> None:
        # apt's hook runs needrestart with -m u, and a snippet can read $opt_m.
        m = self.machine()
        m.needrestart_conf()
        m.snippet("99-later.conf", "$nrconf{override_rc}{qr(^sysbox)} = 1 if defined $opt_m && $opt_m eq 'u';\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("sysbox.service: would restart in -m u ((?^:^sysbox))", result.stderr)

    def test_a_snippet_needrestart_cannot_parse_fails_the_step(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        m.snippet("99-later.conf", "$nrconf{override_rc}{\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("99-later.conf", result.stderr)
        # needrestart runs under `use strict`, and so does the check: an undeclared array fails it.
        m.snippet("99-later.conf", "$nrconf{override_rc}{qr(^getty@tty3)} = 0;\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('Global symbol "@tty3"', result.stderr)

    def test_an_instance_unit_name_is_written_literally(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        result = m.keeps("getty@tty3.service")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("$nrconf{override_rc}{qr(^getty\\@tty3\\.service$)} = 0;", m.conf.read_text())
        self.assertIn("getty@tty3.service: listed, not restarted", result.stdout)

    def test_a_file_that_differs_is_replaced_and_its_old_text_said(self) -> None:
        m = self.machine()
        m.needrestart_conf()
        m.snippet("50-sysbox.conf", "$nrconf{override_rc}{qr(^sysbox)} = 1;\n")
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("which held: $nrconf{override_rc}{qr(^sysbox)} = 1;", result.stdout)
        self.assertEqual(m.conf.read_text(), WRITTEN)

    def test_this_text_in_a_file_not_root_s_0644_regular_file_is_replaced(self) -> None:
        # needrestart runs the file as root, so a file anyone may write, a link to another file, or a
        # file another owner may change is replaced even when it holds this text.
        m = self.machine()
        m.needrestart_conf()
        _ = m.keeps()
        m.conf.chmod(0o666)
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"replacing {m.conf} (", result.stdout)
        self.assertEqual(stat.S_IMODE(m.conf.stat().st_mode), 0o644)
        elsewhere = m.root / "elsewhere.conf"
        _ = elsewhere.write_text(WRITTEN)
        m.conf.unlink()
        m.conf.symlink_to(elsewhere)
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"replacing {m.conf} (symbolic link, ", result.stdout)
        self.assertFalse(m.conf.is_symlink())
        self.assertEqual(m.conf.read_text(), WRITTEN)
        result = m.keeps(INSTALL_OWNER=f"{os.getuid() + 1}:{os.getgid()}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"replacing {m.conf} (", result.stdout)
        self.assertNotIn("in place already", result.stdout)

    def test_an_entry_that_cannot_be_read_is_replaced_without_reading_it(self) -> None:
        # NrReview2: under `set -euo pipefail` (sysbox.sh's), reading a dangling link at the path
        # failed the step before it wrote, so the file was never repaired.
        m = self.machine()
        m.needrestart_conf()
        m.conf.parent.mkdir()
        gone = m.root / "gone.conf"
        m.conf.symlink_to(gone)
        result = m.checks()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(f"{m.conf} is not a regular file (symbolic link, ", result.stdout)
        self.assertIn(f"to {gone})", result.stdout)
        self.assertTrue(m.conf.is_symlink())
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"replacing {m.conf} (symbolic link, ", result.stdout)
        self.assertFalse(m.conf.is_symlink())
        self.assertEqual(m.conf.read_text(), WRITTEN)
        if os.getuid() != 0:
            # A file this user cannot read: its old text cannot be said, and it is replaced.
            m.conf.chmod(0)
            result = m.keeps()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f"replacing {m.conf} (regular file, ", result.stdout)
            self.assertEqual(m.conf.read_text(), WRITTEN)

    def test_a_fifo_in_the_files_place_is_never_opened(self) -> None:
        # NrProof2: --check read a FIFO at the path and waited for a writer that never came.
        m = self.machine()
        m.needrestart_conf()
        m.conf.parent.mkdir()
        os.mkfifo(m.conf)
        result = m.checks(timeout=20)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"{m.conf} is not a regular file (fifo, ", result.stdout)
        self.assertNotIn("listed", result.stdout)
        self.assertTrue(stat.S_ISFIFO(m.conf.lstat().st_mode))
        result = m.keeps(timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"replacing {m.conf} (fifo, ", result.stdout)
        self.assertEqual(m.conf.read_text(), WRITTEN)

    def test_a_directory_in_the_files_place_fails_the_step(self) -> None:
        m = self.machine()
        m.conf.mkdir(parents=True)
        result = m.keeps()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(list(m.conf.iterdir()), [])
        self.assertEqual([p.name for p in m.conf.parent.iterdir()], ["50-sysbox.conf"])

    def test_sudo_is_sudo_n_only_for_a_caller_that_asks_for_it(self) -> None:
        # installers/agent-clean-timer.sh promises that every write it makes goes through `sudo -n`,
        # which fails rather than ask for a password. sysbox.sh and every other caller keep plain sudo.
        m = self.machine()
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(m.sudo_calls())
        self.assertEqual([c for c in m.sudo_calls() if c.startswith("sudo -n ")], [])
        m = self.machine()
        result = m.keeps(sudo_n=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(m.conf.read_text(), WRITTEN)
        self.assertTrue(m.sudo_calls())
        self.assertEqual([c for c in m.sudo_calls() if not c.startswith("sudo -n ")], [])

    def test_an_opt_in_in_the_environment_changes_no_callers_sudo(self) -> None:
        # NrReview2: an exported SUDO_NONINTERACTIVE reached sysbox.sh's writes through lib.sh.
        m = self.machine()
        result = m.keeps(SUDO_NONINTERACTIVE="yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(m.sudo_calls())
        self.assertEqual([c for c in m.sudo_calls() if c.startswith("sudo -n ")], [])

    def test_a_machine_without_needrestart_gets_the_file_for_later(self) -> None:
        m = self.machine()
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(m.conf.read_text(), WRITTEN)
        self.assertIn("needrestart is not installed", result.stdout)

    def test_only_unit_names_are_written(self) -> None:
        m = self.machine()
        result = m.keeps("sysbox)} = 1; #")
        self.assertEqual(result.returncode, 2)
        self.assertFalse(m.conf.exists())

    @unittest.skipUnless(SYSTEM_CONF.is_file() and SYSTEM_NEEDRESTART.is_file(), "this machine has no needrestart")
    def test_this_machines_needrestart_conf_restarts_neither(self) -> None:
        m = self.machine()
        m.needrestart_conf(SYSTEM_CONF.read_text(), SYSTEM_NEEDRESTART.read_text())
        m.units(*SYSBOX_UNITS)
        result = m.keeps()
        self.assertEqual(result.returncode, 0, result.stderr)
        for unit in SYSBOX_UNITS:
            self.assertIn(f"{unit}: listed, not restarted", result.stdout)
