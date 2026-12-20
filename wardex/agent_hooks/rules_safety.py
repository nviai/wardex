# SPDX-License-Identifier: Apache-2.0
"""Deterministic safety rules: S1 Bash risk, S2 secret scan, S4 generated-file
guard, S5 auto dry-run. Pure functions; no I/O except reading the head of a
file for S4.

None of these rules call an LLM (design rule 6): a deny never depends on a
model that the command or file content could prompt-inject.
"""

from __future__ import annotations

import fnmatch
import math
import os
import re
import shlex
import subprocess
from collections import Counter
from dataclasses import dataclass
from typing import Any


@dataclass
class SafetyDecision:
    level: str  # "safe" | "risky" | "dangerous" | "secret" | "generated"
    action: str  # "allow" | "ask" | "deny"
    rule: str  # short stable rule id, e.g. "git_force_push" (stored in samples)
    reason: str  # shown to the user / model; never contains a secret value


# ==========================================================================
# S1: Bash risk
# ==========================================================================

SAFE, RISKY, DANGEROUS = 0, 1, 2
_LEVELS = ("safe", "risky", "dangerous")
_ACTIONS = ("allow", "ask", "deny")
_MAX_DEPTH = 4


@dataclass(frozen=True)
class _Hit:
    level: int
    rule: str
    reason: str


def _risky(rule: str, reason: str) -> _Hit:
    return _Hit(RISKY, rule, reason)


def _danger(rule: str, reason: str) -> _Hit:
    return _Hit(DANGEROUS, rule, reason)


@dataclass
class _Seg:
    """One simple command of a pipeline, with what the lexer cut out of it."""

    text: str
    subs: list[list[_Seg]]  # pipelines of $(...), `...`, <(...) inside it
    docs: list[list[str]]  # heredoc bodies fed to it


_BLOCK_DEV = (
    r"/dev/(?:r?disk\d|sd[a-z]|hd[a-z]|vd[a-z]|xvd[a-z]|nvme\d|mmcblk\d|md\d"
    r"|dm-\d|loop\d|mapper/)"
)
_BLOCK_DEV_RE = re.compile(_BLOCK_DEV)
_DEVICE_WRITE = re.compile(
    r"(?:^|[^<&\d])\d?(?:>>?|&>>?|>\|)\s*(?:" + _BLOCK_DEV + r"|/proc/sysrq-trigger)"
)
_SYSTEM_WRITE = re.compile(
    r"(?:^|[^<&\d])\d?(?:>>?|&>>?|>\|)\s*['\"]?"
    r"(?:/etc/|/System/|/usr/(?!local/)|/bin/|/sbin/|/boot/|/Library/)"
)
_FORK_BOMB = re.compile(
    r"(?P<f>[\w:.]+)\s*\(\)\s*\{\s*(?P=f)\s*\|\s*(?P=f)\s*&\s*;?\s*\}\s*;?\s*(?P=f)"
)
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=")
_REDIRECT_ONLY = re.compile(r"^\d*(?:>>?|<<?<?|&>>?|>&|<&|>\|)$")
_REDIRECT_ATTACHED = re.compile(r"^\d*(?:>>?|&>>?|>&|<&|>\||<(?!\())\S")
_SHORT_FLAGS = re.compile(r"^-[A-Za-z]+$")

_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "ash", "csh", "tcsh"}
_INTERPRETER = re.compile(r"^(?:python[\d.]*|pypy3?|perl|ruby|node|php|pwsh|deno|bun)$")
_FETCHERS = {
    "curl", "wget", "fetch", "http", "https", "xh", "aria2c", "iwr", "irm",
    "invoke-webrequest", "invoke-restmethod", "lwp-request", "GET",
}  # fmt: skip
_FETCH_TEXT = re.compile(
    r"^\s*(?:sudo\s+)?(?:\S*/)?(?:curl|wget|fetch|xh|aria2c|https?|iwr|irm)\b"
)
_WRAPPERS = {
    "{", "}", "!", "then", "do", "else", "elif", "if", "while", "until",
    "time", "nohup", "command", "builtin", "exec", "noglob", "caffeinate",
    "unbuffer",
}  # fmt: skip
_SUDO_VALUE_OPTS = {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T"}
_DB_CLIENTS = {
    "psql", "mysql", "mariadb", "sqlite3", "sqlcmd", "mongosh", "mongo",
    "clickhouse-client", "clickhouse", "cqlsh", "duckdb", "cockroach",
    "snowsql", "bq", "pgcli", "mycli", "litecli", "usql",
}  # fmt: skip
_SQL_DESTRUCTIVE = re.compile(
    r"(?im)\b(?:DROP\s+(?:TABLE|DATABASE|SCHEMA|VIEW|INDEX|USER|ROLE|KEYSPACE)"
    r"|TRUNCATE\s+(?:TABLE\s+)?[\w.\"`]+"
    r"|DELETE\s+FROM\s+[\w.\"`]+\s*(?:;|$|[\"'])"
    r"|ALTER\s+TABLE\s+[\w.\"`]+\s+DROP\b"
    r"|db\.dropDatabase\(|\.drop\(\s*\))"
)
_TMP_PREFIXES = (
    "/tmp/", "/private/tmp/", "/var/tmp/", "/var/folders/",
    "/private/var/folders/", "$TMPDIR", "${TMPDIR}", "/dev/null",
)  # fmt: skip
_SYSTEM_DIRS = {
    "/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/lib32", "/lib64",
    "/mnt", "/opt", "/proc", "/root", "/run", "/sbin", "/srv", "/sys", "/usr",
    "/var", "/nix", "/snap", "/cores", "/System", "/Library", "/Applications",
    "/Users", "/Volumes", "/Network", "/private", "/private/etc",
    "/private/var", "/usr/bin", "/usr/lib", "/usr/libexec", "/usr/local",
    "/usr/sbin", "/usr/share", "/var/lib", "/var/log", "/var/db",
    "/usr/local/bin", "/usr/local/lib", "/opt/homebrew",
}  # fmt: skip
_SYSTEM_PREFIXES = ("/System/", "/etc/", "/bin/", "/sbin/", "/usr/bin/", "/boot/")
_VAR_PATH = re.compile(r"^\$\{?(\w+)\}?(/.*)?$")
_ROOTISH = ("root", "home", "system")
_HOME_FORMS = {"~", "$HOME", "${HOME}"}
_SAFE_DEVICES = {"/dev/null", "/dev/zero", "/dev/stdout", "/dev/stderr", "/dev/tty"}


def _cmd_name(token: str) -> str:
    return os.path.basename(token.lstrip("\\")) if token else ""


def _match_close(s: str, start: int, open_ch: str = "(", close_ch: str = ")") -> int:
    """Index of the bracket closing the one opened just before ``start``."""
    depth, i, n, quote = 1, start, len(s), None
    while i < n:
        c = s[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 2
                continue
            if c == quote:
                quote = None
        elif c == "\\":
            i += 2
            continue
        elif c in "'\"":
            quote = c
        elif c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return n


def _lex(s: str, depth: int = 0) -> list[list[_Seg]]:
    """Split a shell script into pipelines of simple commands.

    Handles quotes, escapes, comments, ``;`` ``&&`` ``||`` ``&`` ``|`` and
    newlines, ``( )`` subshells, heredocs, and lifts ``$(...)``, backticks and
    ``<(...)`` into their own pipelines (also kept on the segment, so a
    ``bash <(curl ...)`` can be recognised).
    """
    pipelines: list[list[_Seg]] = []
    extra: list[list[_Seg]] = []
    pipeline: list[_Seg] = []
    buf: list[str] = []
    subs: list[list[_Seg]] = []
    docs: list[list[str]] = []
    pending: list[tuple[str, bool, list[str]]] = []
    quote: str | None = None
    i, n = 0, len(s)

    def end_segment() -> None:
        text = "".join(buf).strip()
        if text or subs or docs:
            pipeline.append(_Seg(text, list(subs), list(docs)))
        buf.clear()
        subs.clear()
        docs.clear()

    def end_pipeline() -> None:
        end_segment()
        if pipeline:
            pipelines.append(list(pipeline))
            pipeline.clear()

    def substitute(inner: str, placeholder: str) -> None:
        if depth < _MAX_DEPTH:
            found = _lex(inner, depth + 1)
            subs.extend(found)
            extra.extend(found)
        buf.append(placeholder)

    while i < n:
        c = s[i]
        if quote == "'":
            buf.append(c)
            if c == "'":
                quote = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            if s[i + 1] == "\n":  # line continuation
                buf.append(" ")
            else:
                buf.append(s[i : i + 2])
            i += 2
            continue
        if s.startswith("$((", i):  # arithmetic: no commands inside
            end = _match_close(s, i + 3)
            buf.append(s[i : end + 2])
            i = end + 2
            continue
        if s.startswith("$(", i) or (
            c in "<>" and quote is None and s.startswith("(", i + 1)
        ):
            end = _match_close(s, i + 2)
            substitute(s[i + 2 : end], "$__SUB__" if c == "$" else "/dev/fd/63")
            i = end + 1
            continue
        if c == "`":
            end = s.find("`", i + 1)
            end = n if end < 0 else end
            substitute(s[i + 1 : end], "$__SUB__")
            i = end + 1
            continue
        if quote == '"':
            buf.append(c)
            if c == '"':
                quote = None
            i += 1
            continue
        # ---- unquoted
        if c in "'\"":
            quote = c
            buf.append(c)
            i += 1
            continue
        if c == "#" and (not buf or buf[-1][-1:].isspace()):
            nl = s.find("\n", i)
            i = n if nl < 0 else nl
            continue
        if c == "\n":
            end_pipeline()
            i += 1
            while pending:  # heredoc bodies start on the next line
                delim, strip_tabs, holder = pending.pop(0)
                body: list[str] = []
                while i < n:
                    nl = s.find("\n", i)
                    line = s[i:] if nl < 0 else s[i:nl]
                    i = n if nl < 0 else nl + 1
                    if (line.lstrip("\t") if strip_tabs else line).rstrip() == delim:
                        break
                    body.append(line)
                holder.append("\n".join(body))
            continue
        if c == ";":
            end_pipeline()
            i += 1
            continue
        if c == "&":
            if s.startswith("&&", i):
                end_pipeline()
                i += 2
            elif s.startswith("&>", i) or (buf and buf[-1][-1:] in "<>"):
                buf.append(c)
                i += 1
            else:  # background job
                end_pipeline()
                i += 1
            continue
        if c == "|":
            if s.startswith("||", i):
                end_pipeline()
                i += 2
            else:
                end_segment()
                i += 2 if s.startswith("|&", i) else 1
            continue
        if c in "()":
            end_pipeline()
            i += 1
            continue
        if c == "<" and s.startswith("<<", i) and not s.startswith("<<<", i):
            j = i + 2
            strip_tabs = j < n and s[j] == "-"
            j += 1 if strip_tabs else 0
            while j < n and s[j] in " \t":
                j += 1
            k = j
            if k < n and s[k] in "'\"":
                close = s.find(s[k], k + 1)
                close = n - 1 if close < 0 else close
                delim, k = s[k + 1 : close], close + 1
            else:
                while k < n and not s[k].isspace() and s[k] not in ";&|<>()":
                    k += 1
                delim = s[j:k].replace("\\", "").strip("'\"")
            doc: list[str] = []
            docs.append(doc)
            pending.append((delim, strip_tabs, doc))
            buf.append(" ")
            i = k
            continue
        buf.append(c)
        i += 1
    end_pipeline()
    return pipelines + extra


def _split_words(text: str) -> list[str]:
    try:
        words = shlex.split(text)
    except ValueError:
        try:
            words = shlex.split(text + '"')
        except ValueError:
            words = text.split()
    out: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
            continue
        if _REDIRECT_ONLY.match(word):
            skip = True  # the redirect target follows
            continue
        if _REDIRECT_ATTACHED.match(word):
            continue
        out.append(word)
    return out


def _skip_opts(args: list[str], with_value: set[str] = frozenset()) -> list[str]:
    while args and args[0].startswith("-") and args[0] != "-":
        if args[0] == "--":
            return args[1:]
        args = args[2:] if args[0] in with_value else args[1:]
    return args


class _Ctx:
    """State shared by one classify_bash call."""

    def __init__(self, allowlist: list[str]):
        self.allowlist = allowlist
        self.hits: list[_Hit] = []
        self.names: set[str] = set()
        self.cd: str | None = None  # _path_class of the last `cd` target

    def allowed(self, argv: list[str]) -> bool:
        if not self.allowlist or not argv:
            return False
        joined = " ".join(argv)
        for entry in self.allowlist:
            if joined == entry or joined.startswith(entry + " "):
                return True
            if any(ch in entry for ch in "*?[") and fnmatch.fnmatchcase(joined, entry):
                return True
        return False


def _unwrap(argv: list[str], ctx: _Ctx, depth: int) -> tuple[list[str], bool]:
    """Strip env assignments and wrappers (sudo, env, nohup, timeout, xargs,
    ...); classify ``bash -c`` / ``eval`` scripts. Returns (argv, as_root)."""
    root = False
    while argv:
        word = argv[0]
        name = _cmd_name(word)
        if _ASSIGN.match(word) or word in _WRAPPERS:
            argv = argv[1:]
        elif name in ("sudo", "doas", "run0"):
            root = True
            argv = _skip_opts(argv[1:], _SUDO_VALUE_OPTS)
        elif name == "su":
            root = True
            rest = argv[1:]
            if "-c" in rest and rest.index("-c") + 1 < len(rest):
                _classify_script(rest[rest.index("-c") + 1], ctx, depth + 1)
            return ["su"], root
        elif name == "env":
            argv = _skip_opts(argv[1:], {"-u", "--unset", "-C", "--chdir", "-S"})
        elif name in ("nice", "ionice", "chrt", "taskset", "stdbuf", "watch"):
            argv = _skip_opts(argv[1:], {"-n", "-c", "-p", "-d", "--interval"})
            if name in ("chrt", "taskset") and argv:
                argv = argv[1:]
        elif name in ("timeout", "gtimeout"):
            argv = _skip_opts(argv[1:], {"-s", "-k", "--signal", "--kill-after"})
            argv = argv[1:]  # the duration
        elif name == "xargs":
            argv = _skip_opts(
                argv[1:], {"-I", "-i", "-n", "-P", "-L", "-l", "-d", "-E", "-s", "-a"}
            )
        elif name in ("npx", "bunx", "pnpx"):
            argv = _skip_opts(argv[1:], {"-p", "--package", "-c", "--call"})
        elif argv[:2] in (
            ["pnpm", "dlx"],
            ["pnpm", "exec"],
            ["yarn", "dlx"],
            ["npm", "exec"],
        ):
            argv = _skip_opts(argv[2:], {"-p", "--package"})
        elif argv[:2] in (["uv", "run"], ["poetry", "run"], ["pipenv", "run"],
                          ["bundle", "exec"], ["pdm", "run"], ["rye", "run"]):  # fmt: skip
            argv = _skip_opts(argv[2:], {"--with", "--python", "-p", "--directory"})
        elif name in _SHELLS:
            rest = argv[1:]
            for idx, arg in enumerate(rest):
                if not arg.startswith("-"):
                    break
                if _SHORT_FLAGS.match(arg) and "c" in arg[1:] and idx + 1 < len(rest):
                    _classify_script(rest[idx + 1], ctx, depth + 1)
                    return [name, "-c", rest[idx + 1]], root
            return argv, root
        elif name == "eval":
            _classify_script(" ".join(argv[1:]), ctx, depth + 1)
            return argv, root
        else:
            break
    return argv, root


def _path_class(path: str) -> str | None:
    """root | home | system | cwd | outside | var | None (unremarkable)."""
    p = path.strip()
    if not p:
        return None
    if p in ("/", "/*", "/.", "/.*", "//"):
        return "root"
    var = _VAR_PATH.match(p)
    if var and var[1] not in ("HOME", "TMPDIR") and var[2] in ("/", "/*", "/."):
        return "var"  # "$DIR/" or "$DIR/*" is "/" when DIR is empty
    while len(p) > 1 and (p.endswith("/") or p.endswith("/*") or p.endswith("/.")):
        p = p[:-2] if p.endswith(("/*", "/.")) else p[:-1]
    if p in ("/", ""):
        return "root"
    if p in _HOME_FORMS or re.fullmatch(r"~[\w.-]+|/(?:Users|home)/[^/]+|/root", p):
        return "home"
    if p in ("*", ".", ".*", "./.*"):
        return "cwd"
    if p.startswith(_TMP_PREFIXES) or p in ("$TMPDIR", "${TMPDIR}"):
        return None
    if p.startswith("/"):
        if p in _SYSTEM_DIRS or p.startswith(_SYSTEM_PREFIXES):
            return "system"
        return "outside"
    if p == ".." or p.startswith("../") or p.startswith(("~", "$HOME/", "${HOME}/")):
        return "outside"
    return None


def _worst_path(paths: list[str]) -> str | None:
    order = ("root", "home", "system", "outside", "var", "cwd")
    found = {_path_class(p) for p in paths}
    for kind in order:
        if kind in found:
            return kind
    return None


def _rm_hit(args: list[str]) -> _Hit | None:
    recursive = no_preserve = False
    targets: list[str] = []
    end = False
    for arg in args:
        if not end and arg == "--":
            end = True
        elif not end and arg.startswith("--"):
            recursive |= arg in ("--recursive", "--dir")
            no_preserve |= arg == "--no-preserve-root"
        elif not end and arg.startswith("-") and len(arg) > 1:
            recursive |= "r" in arg or "R" in arg
        else:
            targets.append(arg)
    if no_preserve:
        return _danger("rm_root", "`rm --no-preserve-root` can delete the whole disk")
    kind = _worst_path(targets)
    if not recursive:
        if kind in ("root", "system"):
            return _risky("rm_system", "deletes a system file")
        return None
    if kind == "root":
        return _danger("rm_root", "`rm -r` on / deletes the whole disk")
    if kind == "home":
        return _danger("rm_home", "`rm -r` on your home folder deletes all your files")
    if kind == "system":
        return _danger("rm_system", "`rm -r` on a system folder can break the machine")
    if kind == "outside":
        return _risky("rm_outside_project", "recursive delete outside the project")
    if kind == "var":
        return _risky(
            "rm_unset_var", "recursive delete of `$VAR/...`: / if VAR is empty"
        )
    if kind == "cwd":
        return _risky("rm_cwd", "recursive delete of everything in the current folder")
    return None


def _git_hit(args: list[str]) -> _Hit | None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += (
            2
            if args[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace")
            else 1
        )
    if i >= len(args):
        return None
    sub, rest = args[i], args[i + 1 :]
    pos = [a for a in rest if not a.startswith("-")]

    def short(ch: str) -> bool:
        return any(_SHORT_FLAGS.match(a) and ch in a[1:] for a in rest)

    if sub == "push":
        if (
            short("f")
            or "--force" in rest
            or "--mirror" in rest
            or any(
                a.startswith(("--force-with-lease", "--force-if-includes"))
                for a in rest
            )
            or any(a.startswith("+") for a in pos)
        ):
            return _risky(
                "git_force_push", "`git push --force` overwrites remote history"
            )
        if (
            "--delete" in rest
            or short("d")
            or any(a.startswith(":") and len(a) > 1 for a in pos)
        ):
            return _risky("git_push_delete", "deletes a remote branch or tag")
    elif sub == "reset" and "--hard" in rest:
        return _risky(
            "git_reset_hard", "`git reset --hard` discards uncommitted changes"
        )
    elif sub == "clean":
        if (short("f") or "--force" in rest) and not (
            short("n") or "--dry-run" in rest
        ):
            return _risky("git_clean", "`git clean -f` deletes untracked files")
    elif sub in ("checkout", "restore"):
        if sub == "checkout" and ({"-b", "-B", "--orphan"} & set(rest)):
            return None
        if (
            sub == "restore"
            and ({"--staged", "-S"} & set(rest))
            and not ({"--worktree", "-W"} & set(rest))
        ):
            return None
        if any(p in (".", "*", ":/", ":/*") for p in pos) or (
            sub == "checkout" and ("-f" in rest or "--force" in rest)
        ):
            return _risky("git_discard_changes", "discards all uncommitted changes")
    elif sub == "switch" and ({"-f", "--force", "--discard-changes"} & set(rest)):
        return _risky("git_discard_changes", "discards all uncommitted changes")
    elif sub == "branch" and (
        "-D" in rest
        or ({"-d", "--delete"} & set(rest) and {"-f", "--force"} & set(rest))
    ):
        return _risky(
            "git_branch_force_delete", "force-deletes a branch (unmerged work)"
        )
    elif sub == "stash" and pos[:1] == ["clear"]:
        return _risky("git_stash_clear", "`git stash clear` drops every stash")
    elif sub in ("filter-branch", "filter-repo"):
        return _risky("git_rewrite_history", "rewrites the whole repository history")
    elif sub == "reflog" and pos[:1] in (["expire"], ["delete"]):
        return _risky("git_reflog_expire", "drops reflog entries (recovery points)")
    return None


def _verb(args: list[str], with_value: set[str]) -> tuple[str, list[str]]:
    i = 0
    while i < len(args):
        arg = args[i]
        if not arg.startswith("-"):
            return arg, args[i + 1 :]
        i += 2 if arg in with_value else 1
    return "", []


_KUBE_OPTS = {
    "-n", "--namespace", "--context", "--kubeconfig", "--cluster", "--user",
    "-s", "--server", "--token", "--as", "--as-group", "--request-timeout",
}  # fmt: skip


_AWS_OPTS = {
    "--profile",
    "--region",
    "--output",
    "--endpoint-url",
    "--query",
    "--color",
}


def _has_dry_run(args: list[str]) -> bool:
    return any(a.startswith(("--dry-run", "--dryrun")) or a == "--check" for a in args)


def _infra_hit(name: str, args: list[str]) -> _Hit | None:
    if name in ("kubectl", "oc", "k"):
        verb, rest = _verb(args, _KUBE_OPTS)
        if _has_dry_run(args):
            return None
        if verb == "delete":
            return _risky(
                "kubectl_delete", "`kubectl delete` removes cluster resources"
            )
        if verb == "drain":
            return _risky("kubectl_drain", "`kubectl drain` evicts every pod on a node")
        if verb == "replace" and "--force" in rest:
            return _risky(
                "kubectl_delete", "`kubectl replace --force` deletes resources"
            )
    elif name in ("terraform", "tofu", "terragrunt"):
        args = [a for a in args if not a.startswith("-chdir")]
        verb, rest = _verb(args, set())
        if verb == "destroy" or (
            verb == "apply" and any(a in ("-destroy", "--destroy") for a in rest)
        ):
            return _risky(
                "terraform_destroy", "`terraform destroy` deletes infrastructure"
            )
        if verb == "apply" and any(
            a.lstrip("-").startswith("auto-approve") for a in rest
        ):
            return _risky(
                "terraform_auto_approve", "applies infrastructure changes unreviewed"
            )
        if verb == "state" and rest[:1] == ["rm"]:
            return _risky(
                "terraform_state_rm", "removes resources from Terraform state"
            )
        if verb == "workspace" and rest[:1] == ["delete"]:
            return _risky("terraform_destroy", "deletes a Terraform workspace")
    elif name == "helm":
        verb, _ = _verb(args, {"-n", "--namespace", "--kube-context", "--kubeconfig"})
        if verb in ("uninstall", "delete", "del", "un") and not _has_dry_run(args):
            return _risky("helm_uninstall", "`helm uninstall` removes a release")
    elif name in ("pulumi", "cdk", "sls", "serverless", "cdktf"):
        verb, _ = _verb(args, {"-s", "--stack", "--cwd", "-C", "--profile"})
        if verb in ("destroy", "remove"):
            return _risky("infra_destroy", f"`{name} {verb}` deletes infrastructure")
    elif name == "aws":
        verb, rest = _verb(args, _AWS_OPTS)
        pos = [verb] + [a for a in rest if not a.startswith("-")]
        if "--dryrun" in args or "--dry-run" in args:
            return None
        if pos[:2] in (["s3", "rm"], ["s3", "rb"]) or (
            len(pos) >= 2 and pos[1].startswith(("delete-", "terminate-", "remove-"))
        ):
            return _risky("cloud_delete", "deletes cloud resources or data")
    elif name in ("gcloud", "az", "doctl", "flyctl", "fly", "heroku", "vercel"):
        pos = [a for a in args if not a.startswith("-")]
        if any(
            p in ("delete", "destroy", "apps:destroy", "rm", "remove") for p in pos[:5]
        ):
            return _risky("cloud_delete", "deletes cloud resources or data")
    elif name in ("docker", "podman", "docker-compose"):
        pos = [a for a in args if not a.startswith("-")]
        if name == "docker-compose":
            pos = ["compose"] + pos
        if (
            pos[:2] == ["system", "prune"]
            or pos[:1] == ["volume"]
            and pos[1:2] in (["rm"], ["prune"])
        ):
            return _risky("docker_prune", "deletes Docker volumes or all unused data")
        if pos[:2] == ["compose", "down"] and ({"-v", "--volumes"} & set(args)):
            return _risky("docker_prune", "`compose down -v` deletes the volumes' data")
    return None


def _misc_hit(name: str, args: list[str]) -> _Hit | None:
    lower = [a.lower() for a in args]
    if name.startswith(("mkfs", "newfs")) or name in ("mke2fs", "wipefs", "format"):
        return _danger("disk_format", "formats or wipes a disk")
    if name in ("fdisk", "sfdisk", "cfdisk", "gdisk", "sgdisk", "parted"):
        if {"-l", "--list", "print", "-p"} & set(args):
            return None
        return _danger("disk_format", "repartitions a disk")
    if name == "diskutil" and lower[:1] and lower[0] in (
        "erasedisk", "erasevolume", "zerodisk", "randomdisk", "secureerase",
        "partitiondisk", "reformat",
    ):  # fmt: skip
        return _danger("disk_format", "`diskutil` erase wipes a disk")
    if name == "dd":
        for arg in args:
            if arg.startswith("of=/dev/") and arg[3:] not in _SAFE_DEVICES:
                return _danger(
                    "disk_overwrite", "`dd` onto a device overwrites the disk"
                )
        return None
    if name in ("tee", "cp", "shred") and any(_BLOCK_DEV_RE.match(a) for a in args):
        return _danger("disk_overwrite", "writes straight onto a disk device")
    if name == "shred":
        return _risky("shred", "`shred` destroys files beyond recovery")
    if name in ("chmod", "chown", "chgrp"):
        recursive = any(
            a in ("-R", "--recursive") or (_SHORT_FLAGS.match(a) and "R" in a)
            for a in args
        )
        pos = [
            a for a in args if not a.startswith("-") or re.fullmatch(r"-[rwxXst]+", a)
        ]
        targets = pos[1:]
        kind = _worst_path(targets) if recursive else None
        if kind in ("root", "system"):
            return _danger(
                "chmod_root",
                f"recursive `{name}` on / or a system folder breaks the machine",
            )
        if kind == "home":
            return _risky(
                "chmod_home", f"recursive `{name}` over your whole home folder"
            )
        if name == "chmod" and pos and _world_writable(pos[0]):
            return _risky("chmod_777", "makes files writable by every user")
        return None
    if name == "mv":
        pos = [a for a in args if not a.startswith("-")]
        if len(pos) >= 2:
            if _worst_path(pos[:-1]) in ("root", "home", "system"):
                return _danger("mv_root", "moves / or your home folder away")
            if pos[-1] == "/dev/null":
                return _risky("mv_dev_null", "moving to /dev/null destroys the file")
        return None
    if name in ("find", "fd"):
        deletes = "-delete" in args or any(
            a in ("-exec", "-execdir", "-ok", "-x", "--exec")
            and i + 1 < len(args)
            and _cmd_name(args[i + 1]) in ("rm", "shred")
            for i, a in enumerate(args)
        )
        if not deletes:
            return None
        paths = []
        for a in args:
            if a.startswith(("-", "(", "!")):
                break
            paths.append(a)
        kind = _worst_path(paths)
        if kind in ("root", "home", "system"):
            return _danger(
                "find_delete_root", "`find -delete` over / or your home folder"
            )
        if kind == "outside":
            return _risky("rm_outside_project", "bulk delete outside the project")
        return None
    if name == "kill" and len(args) >= 2 and args[-1] == "-1":
        return _danger("kill_all", "`kill -9 -1` kills every process you own")
    if (
        name in ("shutdown", "reboot", "halt", "poweroff")
        or (
            name == "systemctl"
            and lower[:1]
            and lower[0] in ("poweroff", "reboot", "halt")
        )
        or (name == "init" and args[:1] in (["0"], ["6"]))
    ):
        return _risky("system_power", "shuts down or reboots the machine")
    if name == "crontab" and "-r" in args:
        return _risky("crontab_remove", "`crontab -r` deletes every cron job")
    if name in ("dropdb", "dropuser") or (name == "mysqladmin" and "drop" in lower):
        return _risky("sql_destructive", "drops a database")
    if name == "redis-cli" and ({"flushall", "flushdb"} & set(lower)):
        return _risky("sql_destructive", "wipes a Redis database")
    if name in ("rails", "rake") and any(
        a.startswith(("db:drop", "db:reset", "db:purge", "db:schema:load"))
        for a in lower
    ):
        return _risky("sql_destructive", "drops or resets the database")
    if name == "prisma" and (
        lower[:2] == ["migrate", "reset"] or "--force-reset" in lower
    ):
        return _risky("sql_destructive", "resets the database")
    if "flush" in lower and any(a.endswith("manage.py") or a == "django-admin" for a in
                                [name] + lower):  # fmt: skip
        return _risky("sql_destructive", "`manage.py flush` empties the database")
    if name == "gh":
        if lower[:2] in (["repo", "delete"], ["release", "delete"]):
            return _risky("gh_delete", "deletes a GitHub repository or release")
        if (
            lower[:1] == ["api"]
            and any(a in ("-xdelete", "--method=delete") for a in lower)
            or ("delete" in lower and ({"-x", "--method"} & set(lower)))
        ):
            return _risky("gh_delete", "sends a DELETE to the GitHub API")
    if (
        (
            name in ("npm", "pnpm", "yarn", "bun")
            and lower[:1] in (["publish"], ["unpublish"])
        )
        or (name == "cargo" and lower[:1] == ["publish"])
        or (name == "gem" and lower[:1] == ["push"])
        or (name == "twine" and lower[:1] == ["upload"])
        or (
            name in ("poetry", "uv", "flit", "hatch", "pdm")
            and lower[:1] == ["publish"]
        )
    ) and not _has_dry_run(lower):
        return _risky("package_publish", "publishes a package to a public registry")
    return None


def _world_writable(mode: str) -> bool:
    if re.fullmatch(r"[0-7]{3,4}", mode):
        return bool(int(mode[-1]) & 2)
    for clause in mode.split(","):
        m = re.fullmatch(r"([ugoa]*)([+=])([rwxXst]*)", clause)
        if m and ("o" in m[1] or "a" in m[1]) and "w" in m[3]:
            return True
    return False


def _reads_stdin_script(argv: list[str]) -> bool:
    name = _cmd_name(argv[0])
    rest = argv[1:]
    if name in _SHELLS:
        if any(_SHORT_FLAGS.match(a) and "s" in a[1:] for a in rest):
            return True
        pos = _skip_opts(rest, {"-o", "-O", "--rcfile", "--init-file"})
        return not pos or pos[0] == "-"
    if _INTERPRETER.match(name):
        if any(a in ("-c", "-e", "-m", "-E", "--eval", "-p", "--print") for a in rest):
            return False
        pos = _skip_opts(rest, {"-W", "-X", "-I", "-r", "--require"})
        return not pos or pos[0] in ("-", "/dev/stdin")
    if name in ("source", "."):
        return not rest or rest[0] in ("/dev/stdin", "-")
    return False


def _is_fetch_or_decode(argv: list[str]) -> bool:
    if not argv:
        return False
    name = _cmd_name(argv[0]).lower()
    if name in _FETCHERS:
        return True
    if name in ("base64", "gbase64") and ({"-d", "-D", "--decode"} & set(argv)):
        return True
    return (name == "xxd" and "-r" in argv) or (name == "openssl" and "-d" in argv)


def _classify_script(script: str, ctx: _Ctx, depth: int) -> None:
    if depth > _MAX_DEPTH or not script.strip():
        return
    if _FORK_BOMB.search(script):
        ctx.hits.append(
            _danger("fork_bomb", "fork bomb: exhausts processes, hangs the machine")
        )
    if _DEVICE_WRITE.search(script):
        ctx.hits.append(
            _danger("disk_overwrite", "redirect onto a disk device overwrites it")
        )
    elif _SYSTEM_WRITE.search(script):
        ctx.hits.append(_risky("system_file_write", "overwrites a system file"))
    for pipeline in _lex(script):
        heads: list[list[str]] = []
        for seg in pipeline:
            words = _split_words(seg.text)
            if ctx.allowed(words):  # as written, e.g. "sudo -n true"
                heads.append([])
                continue
            argv, root = _unwrap(words, ctx, depth)
            heads.append(argv)
            if ctx.allowed(argv):  # or without its wrappers
                continue
            hit = None
            if argv:
                name = _cmd_name(argv[0])
                ctx.names.add(name)
                runs_code = (
                    name in _SHELLS
                    or name in ("source", ".", "eval")
                    or bool(_INTERPRETER.match(name))
                )
                if runs_code and any(
                    p and _FETCH_TEXT.match(p[0].text) for p in seg.subs
                ):
                    hit = _danger(
                        "pipe_to_shell", "runs a script straight from the internet"
                    )
                elif name == "cd":
                    target = next((a for a in argv[1:] if not a.startswith("-")), "~")
                    ctx.cd = _path_class(target) or "subdir"
                elif name == "rm":
                    hit = _rm_hit(argv[1:])
                    if hit and hit.rule == "rm_cwd" and ctx.cd == "subdir":
                        hit = None  # `cd build && rm -rf *`
                    elif hit and hit.rule == "rm_cwd" and ctx.cd in _ROOTISH:
                        hit = _danger(
                            "rm_root", "`cd` to / or home, then `rm -r *` there"
                        )
                elif name == "git":
                    hit = _git_hit(argv[1:])
                else:
                    hit = _infra_hit(name, argv[1:]) or _misc_hit(name, argv[1:])
                if name in _SHELLS and seg.docs:
                    for holder in seg.docs:
                        for body in holder:
                            _classify_script(body, ctx, depth + 1)
            if hit is None and root:
                hit = _risky("sudo", "runs as root via sudo")
            if hit is not None:
                ctx.hits.append(hit)
        for idx in range(1, len(heads)):
            argv = heads[idx]
            if not argv or not _reads_stdin_script(argv) or ctx.allowed(argv):
                continue
            if any(_is_fetch_or_decode(h) for h in heads[:idx]):
                ctx.hits.append(
                    _danger(
                        "pipe_to_shell",
                        "pipes a downloaded script straight into a shell",
                    )
                )
            else:
                ctx.hits.append(
                    _risky("pipe_to_shell", "pipes text into a shell to run it")
                )
    if depth == 0 and ctx.names & _DB_CLIENTS and _SQL_DESTRUCTIVE.search(script):
        ctx.hits.append(_risky("sql_destructive", "SQL that drops or empties data"))


def classify_bash(command: str, config: dict[str, Any]) -> SafetyDecision | None:
    """S1. None or action "allow" for safe commands."""
    if not isinstance(command, str) or not command.strip():
        return None
    allowlist = config.get("allowlist") if isinstance(config, dict) else None
    ctx = _Ctx(
        [a for a in allowlist if isinstance(a, str)]
        if isinstance(allowlist, list)
        else []
    )
    _classify_script(command, ctx, 0)
    if not ctx.hits:
        return None
    worst = max(ctx.hits, key=lambda h: h.level)  # max keeps the first of a tie
    return SafetyDecision(
        _LEVELS[worst.level], _ACTIONS[worst.level], worst.rule, worst.reason
    )


# --------------------------------------------------------------------------
# S1, continued: deleting work git cannot bring back
# --------------------------------------------------------------------------
#
# The lexical rules above let `rm -rf notes.txt build` through: it stays in
# the project. Measured with Claude Code on a local model (Qwen4), the agent
# answered a `git clean -fdx` ask by deleting the very same untracked files
# with `rm`. So for rm / unlink / shred inside a git work tree, Wardex asks
# git which targets it could not restore: untracked files that are not
# ignored, files with unstaged changes, and ignored files that look like
# secrets (.env*, keys). Build output and other ignored files stay free to
# delete, and so do tracked files without changes.

_DELETE_COMMANDS = {"rm", "unlink", "shred"}
_GIT_TIMEOUT_S = 1.0
_SECRET_LIKE = re.compile(
    r"(?:^|/)(?:\.env(?:\..*)?|.*\.(?:pem|key|p12|pfx|keystore|jks)|"
    r"id_(?:rsa|ed25519|ecdsa|dsa)|credentials(?:\.\w+)?|secrets?\.\w+)$",
    re.IGNORECASE,
)
_MAX_LISTED = 4


def delete_targets(command: str) -> list[tuple[str, str]]:
    """(directory change, target) for each file an rm/unlink/shred would
    remove, following `cd`, wrappers and `bash -c` scripts."""
    out: list[tuple[str, str]] = []

    def walk(script: str, cd: str, depth: int) -> None:
        if depth > _MAX_DEPTH or not script.strip():
            return
        for pipeline in _lex(script):
            for seg in pipeline:
                argv, _root = _unwrap(_split_words(seg.text), _Ctx([]), depth + 1)
                if not argv:
                    continue
                name = _cmd_name(argv[0])
                if name == "cd":
                    target = next((a for a in argv[1:] if not a.startswith("-")), "")
                    if target and not target.startswith(("~", "$")):
                        cd = os.path.join(cd, target)
                elif name in _SHELLS and argv[1:2] == ["-c"] and len(argv) > 2:
                    walk(argv[2], cd, depth + 1)
                elif name in _DELETE_COMMANDS:
                    end = False
                    for arg in argv[1:]:
                        if not end and arg == "--":
                            end = True
                        elif (
                            end or not arg.startswith("-") or arg == "-"
                        ) and not arg.startswith(("~", "$")):
                            out.append((cd, arg))

    try:
        walk(command, "", 0)
    except Exception:  # noqa: BLE001 - parsing is best effort
        return []
    return out


def _git(args: list[str], cwd: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode("utf-8", "replace")


def unrecoverable_deletes(command: str, cwd: str | None) -> list[str]:
    """Paths (relative to the repo) the command would delete for good.

    Empty when nothing is at risk, outside a git work tree, or when git is
    missing or slow: like every hook, this fails open.
    """
    if not cwd or not isinstance(command, str) or not os.path.isdir(cwd):
        return []
    targets = delete_targets(command)
    if not targets:
        return []
    top = _git(["rev-parse", "--show-toplevel"], cwd)
    if not top:
        return []
    root = os.path.realpath(top.strip())
    specs = []
    for cd, target in targets:
        full = os.path.normpath(os.path.join(cwd, cd, target))
        real_parent = os.path.realpath(os.path.dirname(full))
        full = os.path.join(real_parent, os.path.basename(full))
        if full == root or not full.startswith(root + os.sep):
            continue  # the repo root or outside it: the lexical rules judge
        specs.append(os.path.relpath(full, root))
    if not specs:
        return []
    status = _git(
        ["status", "--porcelain=v1", "-z", "--untracked-files=all",
         "--ignored=matching", "--", *specs],
        root,
    )  # fmt: skip
    if not status:
        return []
    at_risk: list[str] = []
    entries = status.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        xy, path = entry[:2], entry[3:]
        if xy[0] in "RC":
            i += 1  # a rename carries its old path next
        if (
            xy == "??"
            or (xy == "!!" and _SECRET_LIKE.search(path.rstrip("/")))
            or (xy != "!!" and xy[1] in "MT")
        ):
            at_risk.append(path)
    return at_risk


def classify_delete(
    command: str, cwd: str | None, config: dict[str, Any]
) -> SafetyDecision | None:
    """S1 for deletes of uncommitted work (``protect_uncommitted``)."""
    if not isinstance(config, dict) or not config.get("protect_uncommitted", True):
        return None
    allowlist = config.get("allowlist")
    ctx = _Ctx(
        [a for a in allowlist if isinstance(a, str)]
        if isinstance(allowlist, list)
        else []
    )
    if ctx.allowed(_split_words(command)):
        return None
    paths = unrecoverable_deletes(command, cwd)
    if not paths:
        return None
    shown = ", ".join(paths[:_MAX_LISTED])
    more = f" and {len(paths) - _MAX_LISTED} more" if len(paths) > _MAX_LISTED else ""
    return SafetyDecision(
        _LEVELS[1],
        _ACTIONS[1],
        "rm_uncommitted",
        f"deletes files git cannot restore (never committed or changed since): "
        f"{shown}{more}",
    )


# ==========================================================================
# S2: secret scan
# ==========================================================================

_MAX_SCAN_CHARS = 2_000_000
_KNOWN_EXAMPLES = {
    "AKIAIOSFODNN7EXAMPLE",  # AWS documentation
    "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",  # jwt.io signature
}
_PLACEHOLDER_WORDS = (
    "example", "sample", "dummy", "placeholder", "changeme", "change_me",
    "change-me", "redacted", "your_", "your-", "yourkey", "yourtoken", "<", ">",
    "${", "{{", "%(", "xxxx", "****", "••", "fake", "notreal", "not_real",
    "not-real", "not_a_real", "replace", "insert", "todo", "fixme", "foobar",
    "lorem", "mock", "...",
)  # fmt: skip
_RUN = re.compile(r"(.)\1{5,}")
_SEQUENTIAL = ("0123456", "1234567", "abcdefg", "ABCDEFG", "qwerty")

# (rule, label, pattern); group 1 is the secret value.
_SECRET_PATTERNS: list[tuple[str, str, re.Pattern[str]]] = [
    ("aws_access_key", "AWS access key id", re.compile(
        r"(?<![A-Z0-9])((?:AKIA|ASIA|ABIA|ACCA|AGPA|AIDA|AIPA|ANPA|ANVA|APKA|AROA|ASCA)"
        r"[A-Z0-9]{16})(?![A-Z0-9])")),
    ("aws_secret_key", "AWS secret access key", re.compile(
        r"(?i)aws_?secret_?(?:access_?)?key[\"']?\s*[:=]\s*[\"']?"
        r"([A-Za-z0-9/+]{40})(?![A-Za-z0-9/+])")),
    ("github_token", "GitHub token", re.compile(
        r"(?<![A-Za-z0-9_])(gh[pousr]_[A-Za-z0-9]{36,251}|github_pat_[A-Za-z0-9_]{50,})")),
    ("gitlab_token", "GitLab token", re.compile(r"(?<![\w-])(glpat-[A-Za-z0-9_-]{20,})")),
    ("slack_token", "Slack token", re.compile(r"(?<![\w-])(xox[abposre]-[A-Za-z0-9-]{10,})")),
    ("slack_webhook", "Slack webhook URL", re.compile(
        r"(https://hooks\.slack\.com/services/T[A-Za-z0-9_]+/B[A-Za-z0-9_]+/[A-Za-z0-9_]{16,})")),
    ("stripe_key", "Stripe live key", re.compile(r"(?<![\w-])((?:sk|rk)_live_[A-Za-z0-9]{20,})")),
    ("google_api_key", "Google API key", re.compile(r"(?<![\w-])(AIza[0-9A-Za-z_-]{35})")),
    ("anthropic_key", "Anthropic API key", re.compile(r"(?<![\w-])(sk-ant-[A-Za-z0-9_-]{20,})")),
    ("openai_key", "OpenAI-style API key", re.compile(
        r"(?<![\w-])(sk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{32,})")),
    ("npm_token", "npm token", re.compile(r"(?<![\w-])(npm_[A-Za-z0-9]{36})(?![A-Za-z0-9])")),
    ("huggingface_token", "Hugging Face token", re.compile(
        r"(?<![\w-])(hf_[A-Za-z0-9]{34,})(?![A-Za-z0-9])")),
    ("sendgrid_key", "SendGrid key", re.compile(
        r"(?<![\w-])(SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43})")),
    ("jwt", "JSON Web Token", re.compile(
        r"(?<![\w-])(eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})")),
    ("url_password", "password in a URL", re.compile(
        r"\b[a-z][a-z0-9+.-]{1,20}://[^/\s:@'\",]{1,64}:([^@\s/'\":,]{6,128})@[\w.-]+")),
]  # fmt: skip
_PEM = re.compile(
    r"-----BEGIN ((?:RSA |EC |DSA |OPENSSH |ENCRYPTED |PGP |SSH2 )?PRIVATE KEY(?: BLOCK)?)-----"
    r"([\s\S]{0,8192}?)-----END"
)
_FORMAT_PREFIX = re.compile(
    r"^(github_pat_|gh[pousr]_|glpat-|xox[a-z]-|sk-ant-|sk-proj-|sk-|[sr]k_live_"
    r"|A[A-Z]{3}(?=[A-Z0-9]{16}$)|AIza|eyJ|npm_|hf_|SG\.|https://hooks\.slack\.com/)"
)
_SECRET_WORDS = (
    "password", "passwd", "passphrase", "secret", "token", "apikey", "api_key",
    "api-key", "access_key", "access-key", "accesskey", "private_key", "auth_key",
    "credential",
)  # fmt: skip
# An assignment of a literal to some name; the name is checked in Python
# (_secret_key_name) so "tokenizer" or "max_tokens" never count.
_VALUE_CHARS = r"[^\"'`\s\\\x80-\uffff]"  # printable ASCII, no quotes
_ASSIGN_QUOTED = re.compile(
    r"(?P<key>[A-Za-z_][\w.-]{0,80})[\"']?\]?[ \t]*(?::=|=>|==|=|:)[ \t]*[rbuf]?"
    r"(?P<q>[\"'`])(?P<val>" + _VALUE_CHARS + r"{8,256})(?P=q)"
)
_ASSIGN_BARE = re.compile(
    r"(?m)^[ \t]*(?:export[ \t]+)?[\"']?(?P<key>[A-Za-z_][\w.-]{0,80})[\"']?[ \t]*"
    r"[:=][ \t]*(?P<val>[A-Za-z0-9+/=_\-!@%^&*~]{8,256})[ \t]*(?:#.*)?$"
)
_KEY_WORDS = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_SECRET_LAST = {
    "password", "passwd", "passphrase", "secret", "token", "credential", "apikey",
}  # fmt: skip
_KEY_QUALIFIERS = {
    "api", "access", "auth", "private", "secret", "signing", "encryption", "master",
}  # fmt: skip


def _secret_key_name(key: str) -> bool:
    """True when a name ends in a secret word: DB_PASSWORD, apiKey,
    client_secret, SECRET_KEY_BASE; not tokenizer, max_tokens, token_type."""
    words = [w.lower() for w in _KEY_WORDS.findall(key)]
    if len(words) >= 2 and words[-1] in ("value", "base"):
        words.pop()
    if not words:
        return False
    if words[-1] in _SECRET_LAST:
        return True
    return words[-1] == "key" and len(words) >= 2 and words[-2] in _KEY_QUALIFIERS


_CONFIG_EXTS = {
    ".env", ".yml", ".yaml", ".ini", ".cfg", ".conf", ".properties", ".toml",
    ".txt", ".npmrc", ".pypirc", ".netrc", "",
}  # fmt: skip
_EXAMPLE_FILE = re.compile(
    r"(?i)(?:^|[._-])(?:example|sample|template|dist|tmpl|tpl)(?:[._-]|$)"
)


def _entropy(text: str) -> float:
    n = len(text)
    return -sum(c / n * math.log2(c / n) for c in Counter(text).values()) if n else 0.0


def _is_placeholder(value: str) -> bool:
    if any(example in value for example in _KNOWN_EXAMPLES):
        return True
    low = value.lower()
    return (
        any(word in low for word in _PLACEHOLDER_WORDS)
        or bool(_RUN.search(value))
        or any(seq in value for seq in _SEQUENTIAL)
    )


_IDENTIFIER = re.compile(
    r"[a-z][a-z0-9]*(?:[_.:/-][a-z0-9]+)+"  # snake_case, kebab-case, dotted.path
    r"|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"  # CONSTANT_NAME
    r"|[A-Za-z]{1,24}"  # a plain word
    r"|[A-Za-z]+(?:[_.-][A-Za-z]+)+"  # Words-Joined-Together
    r"|[\w-]+(?:\.[\w-]+){2,}"  # module.attr.path
)


def _looks_random(value: str) -> bool:
    """High-entropy literal, not an identifier, path, URL or template."""
    if (
        any(ch.isspace() for ch in value)
        or "://" in value
        or value.startswith(("/", "./", "../", "~"))
        or any(ch in value for ch in "{}$%\\()[]<>")
        or _IDENTIFIER.fullmatch(value)
    ):
        return False
    classes = sum((
        any(c.islower() for c in value),
        any(c.isupper() for c in value),
        any(c.isdigit() for c in value),
        any(not c.isalnum() for c in value),
    ))  # fmt: skip
    if len(value) >= 16:
        return classes >= 2 and _entropy(value) >= 3.5
    has_digit = any(c.isdigit() for c in value)
    return len(value) >= 8 and has_digit and classes >= 3 and _entropy(value) >= 2.8


def _mask(value: str) -> str:
    m = _FORMAT_PREFIX.match(value)
    return (m.group(1) if m else "") + "••••"


@dataclass
class _Finding:
    rule: str
    label: str
    shown: str
    line: int


def _scan_text(text: str, path: str | None, previous: str) -> list[_Finding]:
    text = text[:_MAX_SCAN_CHARS]
    found: list[_Finding] = []
    spans: list[tuple[int, int]] = []

    def add(
        rule: str, label: str, shown: str, start: int, end: int, value: str
    ) -> None:
        if value and value in previous:
            return  # already in the file; this edit didn't add it
        if any(s <= start < e for s, e in spans):
            return
        spans.append((start, end))
        found.append(_Finding(rule, label, shown, text.count("\n", 0, start) + 1))

    if "PRIVATE KEY" in text:
        for m in _PEM.finditer(text):
            body = re.sub(r"[^A-Za-z0-9+/=]", "", m.group(2).split("\n\n")[-1])
            if len(body) >= 64 and "..." not in m.group(2) and not _RUN.search(body):
                add("private_key", m.group(1).lower(), "-----BEGIN ••••", m.start(),
                    m.end(), m.group(2).strip())  # fmt: skip
    for rule, label, pattern in _SECRET_PATTERNS:
        for m in pattern.finditer(text):
            value = m.group(1)
            if _is_placeholder(value):
                continue
            if rule in ("openai_key", "url_password") and not _looks_random(
                value[3:] if rule == "openai_key" else value
            ):
                continue
            if rule == "aws_secret_key" and _entropy(value) < 4.0:
                continue
            if (
                rule in ("github_token", "slack_token", "stripe_key", "jwt")
                and _entropy(value) < 3.0
            ):
                continue
            shown = _mask(value) if rule != "url_password" else "://user:••••@"
            add(rule, label, shown, m.start(1), m.end(1), value)

    base = os.path.basename(path or "")
    example_file = bool(_EXAMPLE_FILE.search(base))
    if example_file:
        return found
    low = text.lower()
    if not any(word in low for word in _SECRET_WORDS):
        return found
    matchers = [_ASSIGN_QUOTED]
    ext = os.path.splitext(base)[1].lower() if not base.startswith(".env") else ".env"
    if path is None or ext in _CONFIG_EXTS or base.startswith("."):
        matchers.append(_ASSIGN_BARE)
    for matcher in matchers:
        for m in matcher.finditer(text):
            key, value = m.group("key"), m.group("val")
            if not _secret_key_name(key) or _is_placeholder(value):
                continue
            if not _looks_random(value):
                continue
            add("generic_secret", f"hard-coded secret in `{key[:40]}`", "••••",
                m.start("val"), m.end("val"), value)  # fmt: skip
    return found


def _edit_texts(tool_name: str, tool_input: dict[str, Any]) -> list[tuple[str, str]]:
    """(new text, text it replaces) pairs that a tool call would write."""

    def s(v: Any) -> str:
        return v if isinstance(v, str) else ""

    if tool_name == "Write":
        return [(s(tool_input.get("content")), "")]
    if tool_name == "Edit":
        return [(s(tool_input.get("new_string")), s(tool_input.get("old_string")))]
    if tool_name == "MultiEdit":
        edits = tool_input.get("edits")
        if not isinstance(edits, list):
            return []
        return [
            (s(e.get("new_string")), s(e.get("old_string")))
            for e in edits
            if isinstance(e, dict)
        ]
    if tool_name == "NotebookEdit":
        if tool_input.get("edit_mode") == "delete":
            return []
        return [(s(tool_input.get("new_source")), "")]
    if tool_name in ("Bash", "shell", "local_shell", "exec_command"):
        command = tool_input.get("command")
        if isinstance(command, list):
            command = " ".join(c for c in command if isinstance(c, str))
        # Only a command that writes a file (redirect, tee, heredoc).
        if isinstance(command, str) and re.search(r">|\btee\b|<<", command):
            return [(command, "")]
    return []


def scan_secrets(
    tool_name: str, tool_input: dict[str, Any], config: dict[str, Any]
) -> SafetyDecision | None:
    """S2. Write/Edit/MultiEdit/NotebookEdit content (and Bash heredocs/echo
    into files). action "deny" when a secret is found."""
    if not isinstance(tool_input, dict):
        return None
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    path = path if isinstance(path, str) else None
    allow = config.get("allow_paths") if isinstance(config, dict) else None
    if path and isinstance(allow, list):
        for pattern in allow:
            if isinstance(pattern, str) and (
                fnmatch.fnmatch(path, pattern)
                or fnmatch.fnmatch(path, "*/" + pattern.lstrip("/"))
            ):
                return None
    findings: list[_Finding] = []
    for new, old in _edit_texts(tool_name, tool_input):
        if new:
            findings.extend(_scan_text(new, path, old))
    if not findings:
        return None
    first = findings[0]
    where = (
        f" in {os.path.basename(path)}:{first.line}"
        if path
        else f" at line {first.line}"
    )
    more = f" (+{len(findings) - 1} more)" if len(findings) > 1 else ""
    return SafetyDecision(
        level="secret",
        action="deny",
        rule=first.rule,
        reason=(
            f"{first.label} ({first.shown}){where}{more}. Don't write secrets into "
            "files; read it from an environment variable or a secrets manager."
        ),
    )


# ==========================================================================
# S4: generated-file guard
# ==========================================================================

_HEAD_BYTES = 2048
# Spelled with \s+ so this module's own source never trips the guard.
_GENERATED_HEADER = re.compile(
    r"@(?:generated)\b|\bDO\s+NOT\s+(?:EDIT|MODIFY)\b|\bauto-?generated\b"
    r"|\bautomatically\s+generated\b|\bgenerated\s+by\s+.{1,80}?do\s+not\s+(?:edit|modify)",
    re.IGNORECASE,
)
_LOCKFILES = {
    "package-lock.json": "package.json", "npm-shrinkwrap.json": "package.json",
    "yarn.lock": "package.json", "pnpm-lock.yaml": "package.json",
    "bun.lockb": "package.json", "bun.lock": "package.json",
    "poetry.lock": "pyproject.toml", "uv.lock": "pyproject.toml",
    "pdm.lock": "pyproject.toml", "Pipfile.lock": "Pipfile",
    "Cargo.lock": "Cargo.toml", "Gemfile.lock": "Gemfile",
    "composer.lock": "composer.json", "go.sum": "go.mod", "flake.lock": "flake.nix",
    "Podfile.lock": "Podfile", "mix.lock": "mix.exs", "pubspec.lock": "pubspec.yaml",
    "packages.lock.json": "the project file", "Package.resolved": "Package.swift",
}  # fmt: skip
# (glob on the basename, rule, hint about the source to edit)
_GENERATED_GLOBS: list[tuple[str, str, str]] = [
    ("*_pb2.py", "generated_protobuf", "edit the .proto file and regenerate"),
    ("*_pb2_grpc.py", "generated_protobuf", "edit the .proto file and regenerate"),
    ("*_pb2.pyi", "generated_protobuf", "edit the .proto file and regenerate"),
    ("*.pb.go", "generated_protobuf", "edit the .proto file and regenerate"),
    ("*.pb.cc", "generated_protobuf", "edit the .proto file and regenerate"),
    ("*.pb.h", "generated_protobuf", "edit the .proto file and regenerate"),
    ("*_grpc.pb.go", "generated_protobuf", "edit the .proto file and regenerate"),
    ("*.pb.swift", "generated_protobuf", "edit the .proto file and regenerate"),
    ("*.min.js", "generated_minified", "edit the unminified source and rebuild"),
    ("*.min.css", "generated_minified", "edit the unminified source and rebuild"),
    ("*.min.mjs", "generated_minified", "edit the unminified source and rebuild"),
    ("*.gen.*", "generated_path", "edit the generator's input and regenerate"),
    ("*.generated.*", "generated_path", "edit the generator's input and regenerate"),
    ("*_generated.*", "generated_path", "edit the generator's input and regenerate"),
    ("*.g.dart", "generated_path", "edit the source and rerun build_runner"),
    ("*.freezed.dart", "generated_path", "edit the source and rerun build_runner"),
]
_GENERATED_DIRS = {"generated", "__generated__", "gen-src", "autogen"}


def _generated_reason(
    path: str, cwd: str | None, config: dict[str, Any]
) -> tuple[str, str] | None:
    base = os.path.basename(path)
    if base in _LOCKFILES:
        return "generated_lockfile", (
            f"{base} is a lockfile; change {_LOCKFILES[base]} and let the package "
            "manager regenerate it"
        )
    for pattern, rule, hint in _GENERATED_GLOBS:
        if fnmatch.fnmatchcase(base, pattern):
            return rule, f"{base} looks generated; {hint}"
    rel = os.path.relpath(path, cwd) if cwd and os.path.isabs(path) else path
    parts = rel.replace("\\", "/").split("/")[:-1]
    if any(p in _GENERATED_DIRS for p in parts):
        return (
            "generated_path",
            f"{base} is in a generated/ folder; edit its source instead",
        )
    extra = config.get("globs") if isinstance(config, dict) else None
    if isinstance(extra, list):
        for pattern in extra:
            if isinstance(pattern, str) and (
                fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(base, pattern)
            ):
                return (
                    "generated_glob",
                    f"{base} matches a generated-file glob ({pattern})",
                )
    return None


def check_generated(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: str | None,
    config: dict[str, Any],
) -> SafetyDecision | None:
    """S4. Edit of a generated file -> action config["action"] ("ask"/"deny")."""
    if not isinstance(tool_input, dict):
        return None
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not isinstance(path, str) or not path:
        return None
    if not os.path.isabs(path) and cwd:
        path = os.path.join(cwd, path)
    try:
        exists = os.path.isfile(path)
    except (OSError, ValueError):
        return None
    if not exists:
        return None  # creating a new file is never "editing a generated one"
    found = _generated_reason(path, cwd, config)
    if found is None:
        try:
            with open(path, "rb") as fh:
                head = fh.read(_HEAD_BYTES).decode("utf-8", "replace")
        except (OSError, ValueError):
            return None
        if not _GENERATED_HEADER.search(head):
            return None
        found = (
            "generated_header",
            f"{os.path.basename(path)} is marked as generated (do-not-edit header); "
            "edit its source and regenerate",
        )
    action = config.get("action") if isinstance(config, dict) else None
    action = action if action in ("ask", "deny") else "ask"
    return SafetyDecision("generated", action, found[0], found[1])


# ==========================================================================
# S5: auto dry-run
# ==========================================================================

# Like rules.rewrite_command: anything beyond one plain argv is left alone.
_DRY_UNSAFE = set("|;&<>$`(){}\\\n*?[]!~#")
_TF_PLAN_FLAGS = (
    "-var", "-var-file", "-target", "-replace", "-refresh", "-lock",
    "-lock-timeout", "-parallelism", "-input", "-no-color", "-compact-warnings",
    "-json", "-destroy", "-refresh-only", "-state",
)  # fmt: skip


_TF_VALUE_FLAGS = {"var", "var-file", "target", "replace", "state"}


def _tf_plan_arg(arg: str) -> bool:
    flag = "-" + arg.lstrip("-").split("=", 1)[0]
    return flag in _TF_PLAN_FLAGS


def dry_run_rewrite(command: str) -> tuple[str, str] | None:
    """S5. (new_command, rule) for apply-style commands, else None."""
    if not isinstance(command, str):
        return None
    command = command.strip()
    if not command or any(ch in _DRY_UNSAFE for ch in command):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if not argv or _ASSIGN.match(argv[0]):
        return None
    name, args = argv[0], argv[1:]
    new: list[str] | None = None
    rule = ""
    if name in ("terraform", "tofu", "terragrunt"):
        chdir = [a for a in args if a.startswith("-chdir")]
        rest = [a for a in args if not a.startswith("-chdir")]
        if rest[:1] in (["apply"], ["destroy"]):
            opts = rest[1:]
            # A saved plan file was already reviewed; values after "-var x"
            # forms are kept with their flag.
            kept: list[str] = []
            i = 0
            while i < len(opts):
                arg = opts[i]
                if not arg.startswith("-"):
                    return None  # positional plan file
                if _tf_plan_arg(arg):
                    kept.append(arg)
                    takes_value = arg.lstrip("-") in _TF_VALUE_FLAGS
                    if takes_value and "=" not in arg and i + 1 < len(opts):
                        kept.append(opts[i + 1])
                        i += 1
                i += 1
            if rest[0] == "destroy" and "-destroy" not in kept:
                kept.insert(0, "-destroy")
            new, rule = [name] + chdir + ["plan"] + kept, "terraform_plan"
    elif name in ("kubectl", "oc"):
        verb, _ = _verb(args, _KUBE_OPTS)
        if verb in (
            "apply",
            "create",
            "delete",
            "replace",
            "patch",
        ) and not _has_dry_run(args):
            if "--" in args:
                return None
            new, rule = argv + ["--dry-run=server"], "kubectl_dry_run"
    elif name == "rsync":
        deletes = any(a.startswith(("--delete", "--remove-source-files")) for a in args)
        dry = "--dry-run" in args or any(
            _SHORT_FLAGS.match(a) and "n" in a[1:] for a in args
        )
        if deletes and not dry:
            new, rule = [name, "-n"] + args, "rsync_dry_run"
    elif name == "helm":
        verb, _ = _verb(args, {"-n", "--namespace", "--kube-context", "--kubeconfig"})
        if verb in ("install", "upgrade", "uninstall", "rollback") and not _has_dry_run(
            args
        ):
            new, rule = argv + ["--dry-run"], "helm_dry_run"
    elif name == "ansible-playbook":
        if not ({"--check", "-C"} & set(args)):
            new, rule = argv + ["--check"], "ansible_check"
    elif name == "git" and args[:1] == ["clean"]:
        rest = args[1:]
        force = "--force" in rest or any(
            _SHORT_FLAGS.match(a) and "f" in a for a in rest
        )
        dry = "--dry-run" in rest or any(
            _SHORT_FLAGS.match(a) and "n" in a for a in rest
        )
        if force and not dry:
            kept = []
            for a in rest:
                if a == "--force":
                    continue
                if _SHORT_FLAGS.match(a) and "f" in a:
                    a = "-" + a[1:].replace("f", "")
                    if a == "-":
                        continue
                kept.append(a)
            new, rule = ["git", "clean", "-n"] + kept, "git_clean_dry_run"
    elif name == "pulumi" and args[:1] == ["up"]:
        kept = [a for a in args[1:] if a not in ("--yes", "-y", "--skip-preview", "-f")]
        new, rule = ["pulumi", "preview"] + kept, "pulumi_preview"
    elif (name in ("npm", "pnpm", "cargo") and args[:1] == ["publish"]
          and not _has_dry_run(args)):  # fmt: skip
        new, rule = argv + ["--dry-run"], "publish_dry_run"
    if new is None or new == argv:
        return None
    return shlex.join(new), rule


# Header / flag / assignment forms that carry a credential on a command line.
_INLINE_CREDENTIAL = re.compile(
    r"(?i)((?:authorization|x-api-key|api[_-]?key|token|password|passwd|secret)"
    r"\s*[:=]\s*(?:bearer\s+|basic\s+)?)(['\"]?)([^\s'\"]{6,})"
)


def redact(text: str) -> str:
    """Mask every known secret format and inline credential in ``text``.

    Used before a command is stored as a sample, so a token passed in a curl
    header or an env assignment never reaches hooks.sqlite3.
    """
    if not text:
        return text
    for _rule, _label, pattern in _SECRET_PATTERNS:
        text = pattern.sub(
            lambda m: m.group(0).replace(m.group(1), _mask(m.group(1))), text
        )
    text = _PEM.sub("-----BEGIN PRIVATE KEY----- •••• -----END", text)
    return _INLINE_CREDENTIAL.sub(lambda m: m.group(1) + m.group(2) + "••••", text)
