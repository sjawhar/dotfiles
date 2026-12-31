#!/bin/bash

DOTFILES_DIR="${DOTFILES_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"

export PATH="${DOTFILES_DIR}/bin:${HOME}/.local/bin:$PATH"

ensure_link() {
    if [[ -d $2 && ! -L $2 ]]; then
        echo "ensure_link: $2 is a directory, not a link to $1; move what it holds that you want into $1, remove it, then re-run" >&2
        return 1
    fi
    if [[ -L $2 && "$(readlink -- "$2")" == "$1" ]]; then
        return 0
    fi
    if [[ -e $2 && ! -L $2 ]] && ! cmp -s "$1" "$2"; then
        echo "ensure_link: $2 is a file that differs from $1; copy it over $1 to keep it or delete it, then re-run" >&2
        diff -u "$1" "$2" >&2 || true
        return 1
    fi
    ln -sfn "$1" "$2"
}

canonical_path() {
    local todo=$1 out="" part hops=0
    case $todo in /*) ;; *) todo="$(pwd -P)/$todo" ;; esac
    while [ -n "$todo" ]; do
        part=${todo%%/*}
        case $todo in */*) todo=${todo#*/} ;; *) todo="" ;; esac
        case $part in
            "" | .) ;;
            ..) out=${out%/*} ;;
            *)
                if [ -L "$out/$part" ]; then
                    hops=$((hops + 1))
                    [ "$hops" -le 40 ] || return 1
                    part=$(readlink -- "$out/$part") || return 1
                    case $part in /*) out="" ;; esac
                    todo="$part/$todo"
                else
                    out="$out/$part"
                fi
                ;;
        esac
    done
    printf '%s\n' "${out:-/}"
}

dotfiles_path() {
    local path tree
    path=$(canonical_path "$1") || return 1
    for tree in "$DOTFILES_DIR" "${HOME}/.dotfiles"; do
        tree=$(canonical_path "$tree") || continue
        case $path in
            "$tree"/*) printf '%s\n' "${path#"$tree"/}"; return 0 ;;
        esac
    done
    return 1
}

omp_viewport_link() {
    local link="$1/viewport.ts" path
    if [ "$(uname -s)" = Darwin ]; then
        ensure_link "${DOTFILES_DIR}/omp/extensions/viewport.ts" "$link"
    elif [ -L "$link" ] && path=$(dotfiles_path "$link"); then
        case $path in
            omp/extensions/viewport.ts) rm -f -- "$link" ;;
            *) [ -e "$link" ] || rm -f -- "$link" ;;
        esac
    fi
}

ensure_clone() {
    local url="$1" dir="$2"
    [ -e "${dir}/.git" ] && return 0
    if [ -e "$dir" ]; then
        echo "Removing non-git directory: $dir" >&2
        rm -rf "$dir"
    fi
    mkdir -p "$(dirname "$dir")"
    git clone --depth 1 "$url" "$dir"
}

ensure_vendor() {
    local url="$1" name="$2" ref="${3:-}"
    local dir="${DOTFILES_DIR}/vendor/${name}"
    if [ ! -e "${dir}/.git" ]; then
        mkdir -p "$(dirname "$dir")"
        git clone --depth 1 "$url" "$dir"
    fi
    git -C "$dir" remote set-url origin "$url"
    if [ -n "$ref" ] && [ "$(git -C "$dir" rev-parse HEAD)" != "$ref" ]; then
        git -C "$dir" fetch --depth 1 origin "$ref"
        git -C "$dir" checkout --detach "$ref"
    fi
}

ensure_command() {
    local name="$1" install_cmd="$2"
    local found
    found=$(command -v "$name" 2>/dev/null) || true
    if [ -n "$found" ] && [ -x "$found" ] && [[ "$found" != "${DOTFILES_DIR}/shims/"* ]]; then
        return 0
    fi
    echo "Installing ${name}..."
    eval "$install_cmd"
    hash -r
    command -v "$name" &>/dev/null || { echo "${name} not found on PATH after install" >&2; return 1; }
}

ensure_json() {
    local file="$1" check="$2" transform="$3" desc="${4:-}"
    jq -e "$check" "$file" > /dev/null 2>&1 && return 0
    [ -n "$desc" ] && echo "$desc"
    local real tmp
    real=$(readlink -f "$file")
    tmp=$(mktemp)
    jq "$transform" "$file" > "$tmp" && mv "$tmp" "$real"
}

unset SUDO_NONINTERACTIVE
root_sudo() {
    if [[ "${SUDO_NONINTERACTIVE:-}" == yes ]]; then
        sudo -n "$@"
    else
        sudo "$@"
    fi
}

stage_root_file() {
    local path="$1" mode="$2" content="$3" dir staged
    dir="${path%/*}"
    if [[ ! -d "$dir" ]]; then
        root_sudo install -d -m 0755 "$dir" || return 1
    fi
    staged="$(root_sudo mktemp "$dir/.${path##*/}.XXXXXX")" || return 1
    if ! printf '%s\n' "$content" | root_sudo tee "$staged" >/dev/null || ! root_sudo chmod "$mode" "$staged"; then
        root_sudo rm -f -- "$staged"
        return 1
    fi
    printf '%s\n' "$staged"
}

write_root_file() {
    local staged
    staged="$(stage_root_file "$@")" || return 1
    if ! root_sudo mv -fT -- "$staged" "$1"; then
        root_sudo rm -f -- "$staged"
        return 1
    fi
}

ensure_needrestart_keeps() {
    local check=no
    if [[ "${1:-}" == --check ]]; then
        check=yes
        shift
    fi
    if (($# < 2)); then
        echo "usage: ensure_needrestart_keeps [--check] <conf.d name> <unit>..." >&2
        return 2
    fi
    local name="$1" root="${INSTALL_ROOT:-}" owner="${INSTALL_OWNER:-0:0}" unit rule conf main program text said dir file
    local entry="" was="" old=""
    local -A checked=()
    shift
    conf="$root/etc/needrestart/conf.d/$name.conf"
    main="$root/etc/needrestart/needrestart.conf"
    program="$root/usr/sbin/needrestart"
    text="# Written by installers/lib.sh (ensure_needrestart_keeps): needrestart lists these services after an upgrade and restarts none."
    for unit; do
        if [[ ! "$unit" =~ ^[A-Za-z0-9_@-][A-Za-z0-9_@.-]*$ ]]; then
            echo "ensure_needrestart_keeps: $unit is not a systemd unit name" >&2
            return 2
        fi
        rule="${unit//./\\.}"
        rule="${rule//@/\\@}"
        if [[ "$unit" == *.* ]]; then
            text+=$'\n'"\$nrconf{override_rc}{qr(^${rule}\$)} = 0;"
            checked[$unit]=1
        else
            text+=$'\n'"\$nrconf{override_rc}{qr(^${rule})} = 0;"
            checked[$unit.service]=1
            for dir in /etc/systemd/system /usr/lib/systemd/system /lib/systemd/system; do
                for file in "$root$dir/$unit"*.service; do
                    if [[ -e "$file" ]]; then checked[${file##*/}]=1; fi
                done
            done
        fi
    done
    if [[ -f "$conf" && ! -L "$conf" ]]; then
        if [[ "$(stat -c '%u:%g %a' -- "$conf")" == "$owner 644" ]] && printf '%s\n' "$text" | cmp -s -- - "$conf"; then
            entry=ok
        else
            entry=regular
            was="$(stat -c '%F, %u:%g %a' -- "$conf" 2>&1)" || true
            old="$(paste -sd ' ' -- "$conf" 2>&1)" || old="(it could not be read: $old)"
        fi
    elif [[ -e "$conf" || -L "$conf" ]]; then
        entry=other
        was="$(stat -c '%F, %u:%g %a' -- "$conf" 2>&1)" || true
        if [[ -L "$conf" ]]; then
            was+=", to $(readlink -- "$conf" 2>&1)" || true
        fi
    fi
    case "$entry" in
        ok)
            echo "ensure_needrestart_keeps: $conf is in place already"
            ;;
        "")
            if [[ "$check" == yes ]]; then
                echo "ensure_needrestart_keeps: $conf is missing; needrestart's configuration was not read"
                return 1
            fi
            ;;
        regular)
            if [[ "$check" == yes ]]; then
                echo "ensure_needrestart_keeps: $conf is not in place ($was; it must be a regular file, $owner 644, with this step's text), and it holds: $old; needrestart's configuration was not read"
                return 1
            fi
            echo "ensure_needrestart_keeps: replacing $conf ($was), which held: $old"
            ;;
        other)
            if [[ "$check" == yes ]]; then
                echo "ensure_needrestart_keeps: $conf is not a regular file ($was); it was not opened, and needrestart's configuration was not read"
                return 1
            fi
            echo "ensure_needrestart_keeps: replacing $conf ($was), which is not a regular file and was not opened"
            ;;
    esac
    if [[ "$entry" != ok ]]; then
        write_root_file "$conf" 0644 "$text" || return 1
        echo "ensure_needrestart_keeps: wrote $conf"
    fi
    if [[ ! -f "$main" ]]; then
        echo "ensure_needrestart_keeps: $main is missing (needrestart is not installed); $conf waits for it"
        return 0
    fi
    if [[ ! -f "$program" ]]; then
        echo "ensure_needrestart_keeps: $program is missing (needrestart is not installed; its configuration was kept); $conf waits for it"
        return 0
    fi
    # shellcheck disable=SC2016
    if ! said="$(perl -e '
        use strict;
        use warnings;
        use Config;
        use File::Glob qw(bsd_glob);
        use File::Temp qw(tempfile);
        my ($program, $main, @units) = @ARGV;
        # needrestart runs as root, and its loader skips, with a warning, a conf.d file it cannot
        # open; this check runs as the installing user. A file it cannot read fails the step.
        (my $confd = $main) =~ s{/[^/]*\z}{/conf.d};
        for my $file ($main, bsd_glob("$confd/*.conf")) {
            -r $file or die "$file cannot be read by this user; run this check as root, or review it by hand\n";
        }
        my $source = do { local $/; open my $fh, "<", $program or die "cannot read $program: $!\n"; <$fh> };
        # needrestart from its start through the line where it evaluates its configuration: its
        # defaults, its options (it puts its arguments back in @ARGV), the change it makes for -m u,
        # and the evaluation itself, of the configuration this step checks.
        my ($head) = $source =~ /\A(.*?^die "Error parsing \$opt_c: \$\@" if\(\$\@\);\n)/ms
            or die "cannot find in $program the line where needrestart evaluates its configuration\n";
        $head =~ s/^our \$opt_c = .*;$/our \$opt_c = \$ENV{ENSURE_NEEDRESTART_KEEPS_CONF};/mg == 1
            or die "cannot find in $program the one line that sets the path of its configuration\n";
        # Perl writes to freed memory when a conf.d snippet names a variable of needrestart (my or
        # our, such as $opt_m or $debian_noninteractive) that needrestart.conf does not name itself:
        # compiling the snippet adds that name to the pad of the eval that runs needrestart.conf,
        # which can move the pad while the foreach of its loader still points into it. The run then
        # warns "Attempt to free unreferenced scalar", aborts or dies by SIGSEGV, as needrestart
        # itself can with that snippet; in CI it failed this step at random. So the eval of the
        # configuration first names, in code that never runs, every variable of needrestart in scope
        # there: each $, @ or % name in its code that compiles there under strict. A snippet then
        # finds the name in place, and every value stays as needrestart has it. The probes run with
        # $@ and the __DIE__ and __WARN__ hooks set aside, so a probe that fails calls no hook a
        # module or PERL5OPT set. A name the code of needrestart does not hold (a lexical of the
        # snippet, named from a string eval inside a foreach of that snippet) is not covered.
        my %nrk_name;
        my $nrk_names = join " ", grep { !$nrk_name{$_}++ } $head =~ /[\$\@%]\w+/g;
        my $nrk_eval = q[eval do { local ($@, $SIG{__DIE__}, $SIG{__WARN__});]
            . q[ my $nrk_seen = join ", ", map { chr(92) . $_ }]
            . q[ grep { eval "no warnings; sub { " . chr(92) . "$_ }" } qw(] . $nrk_names . q[);]
            . q[ "{ no warnings; if (0) { ($nrk_seen) } }\n#line 1\n" } . do {];
        $head =~ s/\A(.*)^eval do \{(?=\n)/$1$nrk_eval/ms
            or die "cannot find in $program the eval of its configuration\n";
        # Then what needrestart does for each service: a unit blacklist_rc matches is dropped, and
        # otherwise the first override_rc entry that matches it, in hash order, decides.
        my $tail = q{
{
    # A line of its own, whatever the configuration printed before it.
    print "\n";
    for my $nrk_rc (split /\n/, $ENV{ENSURE_NEEDRESTART_KEEPS_UNITS}) {
        if (grep { $nrk_rc =~ /$_/ } @{$nrconf{blacklist_rc}}) {
            print "ENSURE_NEEDRESTART_KEEPS\t$nrk_rc\tblacklisted\n";
            next;
        }
        my @nrk_hits = grep { $nrk_rc =~ /$_/ } keys %{$nrconf{override_rc}};
        my @nrk_on = grep { $nrconf{override_rc}{$_} } @nrk_hits;
        print "ENSURE_NEEDRESTART_KEEPS\t$nrk_rc\t",
            (@nrk_hits && !@nrk_on ? "kept" : "restarts\t" . (@nrk_on ? join(", ", @nrk_on) : "no override")), "\n";
    }
    exit 0;
}
};
        # The modules of needrestart load as needrestart loads them, but for Proc::ProcessTable: when
        # NeedRestart::Utils loads, it reads the whole process table, which takes minutes on a busy
        # machine and is not read before the configuration. It gets a table with no process.
        my $process_table_stub = q{
BEGIN {
    unshift @INC, sub {
        my (undef, $file) = @_;
        return unless $file eq "Proc/ProcessTable.pm";
        my $stub = "package Proc::ProcessTable; sub new { bless {}, shift } sub table { [] } 1;\n";
        open my $fh, "<", \$stub or die "cannot serve $file: $!\n";
        return $fh;
    };
}
};
        $ENV{ENSURE_NEEDRESTART_KEEPS_CONF} = $main;
        $ENV{ENSURE_NEEDRESTART_KEEPS_UNITS} = join "\n", @units;
        # Each way needrestart runs: by hand, plain or with -m a or -m e; from the hook apt runs, with
        # -m u; and from that hook under unattended-upgrade, which sets DEBIAN_FRONTEND=noninteractive
        # (/usr/bin/unattended-upgrade). No run sees the DEBIAN_FRONTEND this step was run with.
        my @runs = (["plain", []], ["-m a", ["-m", "a"]], ["-m e", ["-m", "e"]], ["-m u", ["-m", "u"]],
                    ["-m u under unattended-upgrade", ["-m", "u"], "noninteractive"]);
        my %seen;
        for my $run (@runs) {
            my ($label, $args, $frontend) = @$run;
            delete $ENV{DEBIAN_FRONTEND};
            $ENV{DEBIAN_FRONTEND} = $frontend if defined $frontend;
            # The run says on stderr what failed it; Perl also warns there for configurations that
            # still evaluate (a snippet reading a variable of needrestart), and those warnings are
            # dropped.
            my ($err, $errfile) = tempfile(UNLINK => 1);
            my $pid = open(my $out, "-|") // die "cannot fork: $!\n";
            if (!$pid) {
                open(STDERR, ">&", $err) or die "cannot send stderr to $errfile: $!\n";
                exec($^X, "-e", $process_table_stub . $head . $tail, "--", @$args) or die "cannot run $^X: $!\n";
            }
            # A conf.d entry that blocks its reader, such as a FIFO, blocks the run: it gets a limit.
            my $limit = $ENV{ENSURE_NEEDRESTART_KEEPS_SECONDS} || 60;
            my %said;
            {
                local $SIG{ALRM} = sub {
                    kill "KILL", $pid;
                    die "needrestart did not finish evaluating its configuration in the $label run within $limit s;"
                        . " an entry in conf.d that blocks its reader, such as a FIFO, does that\n";
                };
                alarm $limit;
                while (my $line = <$out>) {
                    chomp $line;
                    my ($mark, $rc, $what, $why) = split /\t/, $line, 4;
                    next unless defined $what && $mark eq "ENSURE_NEEDRESTART_KEEPS";
                    $said{$rc} = 1;
                    push @{$seen{$rc}{$what}}, $what eq "restarts" ? "$label ($why)" : $label;
                }
                alarm 0;
            }
            if (!close $out) {
                # How the run ended: a run that dies by a signal, such as SIGSEGV, may print nothing.
                my $how = $? == -1 ? "it could not be waited for ($!)"
                    : $? & 127 ? "Perl was killed by signal " . ($? & 127) . " (SIG" . (split " ", $Config{sig_name})[$? & 127] . ")"
                        . ($? & 128 ? " and dumped core" : "")
                    : "it exited with status " . ($? >> 8);
                seek($err, 0, 0);
                my $why = do { local $/; <$err> } // "";
                die "needrestart could not evaluate its configuration in the $label run: $how; "
                    . ($why eq "" ? "it printed nothing on stderr" : $why !~ /\S/ ? "it printed only white space on stderr"
                        : "its stderr: " . ($why =~ s/\s+\z//r)) . "\n";
            }
            $said{$_} or die "the $label run said nothing of $_\n" for @units;
        }
        my $bad = 0;
        for my $rc (sort @units) {
            my $s = $seen{$rc};
            if ($s->{restarts}) {
                $bad = 1;
                print "$rc: would restart in ", join(", ", @{$s->{restarts}}), "\n";
            } elsif (!$s->{blacklisted}) {
                print "$rc: listed, not restarted\n";
            } elsif (!$s->{kept}) {
                print "$rc: not listed (blacklist_rc), not restarted\n";
            } else {
                print "$rc: not restarted: listed in ", join(", ", @{$s->{kept}}),
                    " and not listed (blacklist_rc) in ", join(", ", @{$s->{blacklisted}}), "\n";
            }
        }
        exit $bad;' "$program" "$main" "${!checked[@]}" 2>&1)"; then
        echo "ensure_needrestart_keeps: cannot show that needrestart never restarts a unit $conf names: ${said//$'\n'/; }" >&2
        return 1
    fi
    printf 'ensure_needrestart_keeps: %s\n' "${said//$'\n'/; }"
}

ensure_sysctl_conf() {
    if (($# != 3)) || [[ -z "$3" ]]; then
        echo "usage: ensure_sysctl_conf <source> <path> <key the source must set>" >&2
        return 2
    fi
    local src="$1" root="${INSTALL_ROOT:-}" conf="${INSTALL_ROOT:-}$2" required="$3"
    local dir staged unapplied
    unapplied="$(sysctl_conf_unapplied "$src" "$root" "$required")" || return 1
    if cmp -s -- "$src" "$conf"; then
        echo "ensure_sysctl_conf: $conf is in place already"
        [[ -n "$unapplied" ]] || return 0
    else
        dir="${conf%/*}"
        if [[ ! -d "$dir" ]]; then
            sudo install -d -m 0755 "$dir" || return 1
        fi
        staged="$(sudo mktemp "$dir/.${conf##*/}.XXXXXX")" || return 1
        if ! sudo install -m 0644 -- "$src" "$staged" || ! sudo mv -fT -- "$staged" "$conf"; then
            sudo rm -f -- "$staged"
            return 1
        fi
        echo "ensure_sysctl_conf: wrote $conf"
    fi
    sudo sysctl -q -p "$conf" || return 1
    unapplied="$(sysctl_conf_unapplied "$src" "$root" "$required")" || return 1
    if [[ -n "$unapplied" ]]; then
        echo "ensure_sysctl_conf: after sysctl -p $conf, ${unapplied//$'\n'/; }" >&2
        return 1
    fi
    echo "ensure_sysctl_conf: the kernel holds every value $conf sets"
}

sysctl_conf_unapplied() {
    local src="$1" root="$2" required="$3" line key IFS=$' \t\n'
    local -a keys=() value live
    local -A want=()
    if [[ ! -r "$src" ]]; then
        echo "ensure_sysctl_conf: cannot read $src" >&2
        return 1
    fi
    while read -r line || [[ -n "$line" ]]; do
        [[ -z "$line" || "$line" == \#* || "$line" == \;* ]] && continue
        read -r key <<<"${line%%=*}"
        read -ra value <<<"${line#*=}"
        if [[ "$line" != *=* || -z "$key" || "$key" == *[[:space:]]* || ${#value[@]} == 0 ]]; then
            echo "ensure_sysctl_conf: $src: not a key = value line: $line" >&2
            return 1
        fi
        [[ -n "${want[$key]+set}" ]] || keys+=("$key")
        want[$key]="${value[*]}"
    done <"$src"
    if [[ -z "${want[$required]+set}" ]]; then
        echo "ensure_sysctl_conf: $src does not set $required" >&2
        return 1
    fi
    for key in "${keys[@]}"; do
        read -ra live <<<"$(cat -- "$root/proc/sys/${key//.//}" 2>/dev/null || true)"
        [[ "${live[*]}" == "${want[$key]}" ]] || echo "the kernel's $key is ${live[*]:-unreadable}, not ${want[$key]}"
    done
}

install_checked_deb() {
    local deb="$1" expected="$2"
    local actual package version installed want state installed_version held pre_depends depends rc
    local -a deps=()
    actual="$(sha256sum -- "$deb")" || return 1
    actual="${actual%% *}"
    if [[ "$actual" != "$expected" ]]; then
        echo "install_checked_deb: SHA-256 of $deb is $actual, expected $expected; installed nothing" >&2
        return 1
    fi
    package="$(dpkg-deb --field "$deb" Package)" || return 1
    version="$(dpkg-deb --field "$deb" Version)" || return 1
    installed="$(dpkg-query -W -f='${db:Status-Want} ${db:Status-Status} ${Version}' "$package" 2>/dev/null)" || {
        rc=$?
        if ((rc != 1)); then
            echo "install_checked_deb: dpkg-query failed for $package (exit $rc); installed nothing" >&2
            return 1
        fi
        installed=""
    }
    read -r want state installed_version <<< "$installed"
    if [[ "$want" == hold && "$installed_version" != "$version" ]]; then
        if [[ -n "$installed_version" ]]; then held="at $installed_version"; else held="(${state//-/ })"; fi
        echo "install_checked_deb: $package is on hold $held; installed nothing (apt-mark unhold $package to install $version)" >&2
        return 1
    fi
    if [[ "$state" == config-files || "$state" == not-installed ]]; then installed_version=""; fi
    if dpkg --compare-versions "$installed_version" gt "$version"; then
        echo "install_checked_deb: $package $installed_version is installed, newer than $version; installed nothing" >&2
        return 1
    fi
    pre_depends="$(dpkg-deb --field "$deb" Pre-Depends)" || return 1
    depends="$(dpkg-deb --field "$deb" Depends)" || return 1
    if [[ -n "$pre_depends" ]]; then deps+=("$pre_depends"); fi
    if [[ -n "$depends" ]]; then deps+=("$depends"); fi
    if ((${#deps[@]})); then
        DEBIAN_FRONTEND=noninteractive apt-get satisfy -y --no-install-recommends "${deps[@]}" || return 1
    fi
    rc=0
    DEBIAN_FRONTEND=noninteractive dpkg -i "$deb" || rc=$?
    if [[ "$want" == hold ]] && ! dpkg --set-selections <<< "$package hold"; then
        echo "install_checked_deb: could not set the hold on $package again; check apt-mark showhold and run apt-mark hold $package" >&2
        return "$((rc == 0 ? 1 : rc))"
    fi
    return "$rc"
}

ensure_box_health_owner() {
    local name="$1"
    local dropin="$HOME/.config/systemd/user/$name.service.d/box-health-owner.conf"
    local owner="${BOX_HEALTH_OWNER:-}"
    if [ -z "$owner" ]; then
        [ -f "$dropin" ] && echo "$name: keeping $(grep -h BOX_HEALTH_OWNER "$dropin"); BOX_HEALTH_OWNER is unset here"
        return 0
    fi
    if ! [[ "$owner" =~ ^01[0-9a-f]{6}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
        echo "$name: BOX_HEALTH_OWNER=$owner is not an omp session id (01xxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx)" >&2
        return 1
    fi
    mkdir -p "$(dirname "$dropin")" || return 1
    printf '[Service]\nEnvironment=BOX_HEALTH_OWNER=%s\n' "$owner" > "$dropin" || return 1
    echo "$name: alerts go to session $owner"
}

user_unit_stopped_on_purpose() {
    local unit="$1" units="${2:-}" state remedy
    local name="${unit%.*}"
    local service="$HOME/.config/systemd/user/$name.service"
    systemctl --user is-active --quiet "$unit" && return 1
    state="$(systemctl --user is-enabled "$unit" 2>/dev/null)" || true
    remedy="systemctl --user enable --now ${units:+$units/}$unit"
    case "$state" in
        disabled) ;;
        linked) state="linked but not enabled" ;;
        masked | masked-runtime) remedy="systemctl --user unmask $unit, then $remedy," ;;
        not-found)
            [[ ("$unit" == *.timer || "$unit" == *.path) && -n "$units" && -L "$service" && "$service" -ef "$units/$name.service" ]] || return 1
            state=disabled
            ;;
        *) return 1 ;;
    esac
    echo "$name: $unit is $state and not running, so someone stopped it on purpose; leaving it alone." \
        "$remedy arms it again."
}

systemctl_reporting() {
    local label="$1" err status=0
    shift
    err="$(systemctl "$@" 2>&1 >/dev/null)" || status=$?
    if ((status)); then
        echo "$label: systemctl $* exited $status${err:+: ${err//$'\n'/; }}" >&2
    elif [[ -n "$err" ]]; then
        printf '%s\n' "$err" >&2
    fi
    return "$status"
}

arm_user_timer() {
    local dir="$1" name="$2" suffix listed
    local units="$HOME/.dotfiles/$dir"
    if [[ -f /.dockerenv ]] || [[ "$(systemd-detect-virt 2>/dev/null)" == docker ]]; then
        echo "$name: this is an agentbox; the host systemd cannot see its ~/.config/systemd." >&2
        echo "  Run $0 from a host shell instead." >&2
        return 1
    fi
    for suffix in service timer; do
        [[ -f "$units/$name.$suffix" ]] || {
            echo "$name: $units/$name.$suffix is missing; advance ~/.dotfiles to a main that has it" >&2
            return 1
        }
    done
    if user_unit_stopped_on_purpose "$name.timer" "$units"; then
        return 0
    fi
    mkdir -p "$HOME/.config/systemd/user" || return 1
    for suffix in service timer; do
        ensure_link "$units/$name.$suffix" "$HOME/.config/systemd/user/$name.$suffix" || return 1
    done
    systemctl_reporting "$name" --user daemon-reload || return
    systemctl_reporting "$name" --user enable --now "$name.timer" || return
    listed="$(systemctl --user list-timers --all "$name.timer")" || {
        local status=$?
        echo "$name: systemctl --user list-timers --all $name.timer exited $status" >&2
        return "$status"
    }
    grep -q -- "$name" <<<"$listed" || {
        echo "$name: timer did not register; see systemctl --user status $name.timer" >&2
        return 1
    }
    echo "$name: armed ($(systemctl --user show -p NextElapseUSecRealtime --value "$name.timer"))"
}

arm_user_service() {
    local dir="$1" name="$2" state
    local units="$HOME/.dotfiles/$dir"
    if [[ -f /.dockerenv ]] || [[ "$(systemd-detect-virt 2>/dev/null)" == docker ]]; then
        echo "$name: this is an agentbox; the host systemd cannot see its ~/.config/systemd." >&2
        echo "  Run $0 from a host shell instead." >&2
        return 1
    fi
    [[ -f "$units/$name.service" ]] || {
        echo "$name: $units/$name.service is missing; advance ~/.dotfiles to a main that has it" >&2
        return 1
    }
    if user_unit_stopped_on_purpose "$name.service" "$units"; then
        return 0
    fi
    mkdir -p "$HOME/.config/systemd/user" || return 1
    ensure_link "$units/$name.service" "$HOME/.config/systemd/user/$name.service" || return 1
    systemctl --user daemon-reload || return 1
    systemctl --user enable --now "$name.service" || return 1
    sleep 2
    state="$(systemctl --user is-active "$name.service" 2>/dev/null)" || true
    [[ "$state" == active ]] || {
        echo "$name: not running after start ($state); see systemctl --user status $name.service" >&2
        return 1
    }
    echo "$name: armed (running, $(systemctl --user show -p MainPID --value "$name.service"))"
}

links_to() {
    local link target
    [[ -L "$1" ]] || return 1
    if ! link="$(realpath -m -- "$1")" || ! target="$(realpath -m -- "$2")" || [[ -z "$link" || -z "$target" ]]; then
        echo "links_to: cannot resolve $1 or $2; the link stays" >&2
        return 2
    fi
    [[ "$link" == "$target" ]]
}

disarm_user_timer() {
    local dir="$1" name="$2" link wants state removed=0 hit
    local -a service_links=()
    local links="$HOME/.config/systemd/user" unit="$HOME/.dotfiles/$1/$2"
    if [[ -f /.dockerenv ]] || [[ "$(systemd-detect-virt 2>/dev/null)" == docker ]]; then
        echo "$name: this is an agentbox; the host systemd cannot see its ~/.config/systemd." >&2
        echo "  Run $0 from a host shell instead." >&2
        return 1
    fi
    link="$links/$name.timer"
    hit=0
    links_to "$link" "$unit.timer" || hit=$?
    ((hit != 2)) || return 1
    if ((hit == 0)); then
        echo "$name: timer was $(systemctl --user is-enabled "$name.timer" 2>&1 || true)/$(systemctl --user is-active "$name.timer" 2>&1 || true); disarming it"
        if [[ -e "$link" ]]; then
            systemctl --user disable --now "$name.timer" || return 1
        else
            state="$(systemctl --user is-active "$name.timer" 2>/dev/null)" || true
            case "$state" in
                active | activating | deactivating | reloading | refreshing)
                    systemctl --user stop "$name.timer" || return 1 ;;
                inactive | failed) ;;
                *)
                    echo "$name: cannot tell whether $name.timer runs (is-active said '$state'); leaving its links" >&2
                    return 1 ;;
            esac
            for wants in "$links"/*.wants/"$name.timer"; do
                hit=0
                links_to "$wants" "$unit.timer" || hit=$?
                ((hit != 2)) || return 1
                ((hit == 0)) || continue
                rm -- "$wants" || return 1
                echo "$name: removed $wants"
            done
        fi
    fi
    link="$links/$name.timer"
    hit=0
    links_to "$link" "$unit.timer" || hit=$?
    ((hit != 2)) || return 1
    if ((hit == 0)); then
        rm -- "$link" || return 1
        echo "$name: removed $link"
        removed=1
    fi
    for link in "$links"/*.wants/"$name.service" "$links/$name.service"; do
        hit=0
        links_to "$link" "$unit.service" || hit=$?
        ((hit != 2)) || return 1
        if ((hit == 0)); then service_links+=("$link"); fi
    done
    if ((${#service_links[@]})) && [[ ! -e "$unit.service" ]]; then
        state="$(systemctl --user is-active "$name.service" 2>/dev/null)" || true
        if [[ "$state" != inactive && "$state" != failed ]]; then
            echo "$name.service: is ${state:-unknown}, but ~/.dotfiles/$dir no longer has its unit; its links stay until it is stopped" >&2
            if ((removed)); then systemctl --user daemon-reload || true; fi
            return 1
        fi
    fi
    for link in "${service_links[@]}"; do
        rm -- "$link" || return 1
        echo "$name: removed $link"
        removed=1
    done
    if ((removed)); then
        systemctl --user daemon-reload || return 1
    fi
}
