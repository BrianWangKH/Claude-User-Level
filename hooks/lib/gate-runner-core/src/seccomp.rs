//! The seccomp filter of the gate sandbox, and of the other sandboxes that share it: a classic BPF program that allows
//! every syscall except a configured list, and sockets of the configured families only, which bwrap loads with
//! `--seccomp FD`. The program is built here as bytes (no
//! seccomp crate): `program` is a pure function of an architecture, the rules and the families; `rules` and
//! `family_numbers` map config names through the tables below (data, not logic).
//! A sandbox that differs from the gates states it in the config (`denied_names_for`), never in a list of its own.
//! The bytes go to an unlinked file (`write_program_file`), whose descriptor is passed to bwrap (`with_seccomp_argv`).

use serde_json::{Map, Value};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Seek, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};

/// `AUDIT_ARCH_X86_64` (`EM_X86_64` with the 64-bit and little-endian flags): the only architecture the filter allows.
pub const AUDIT_ARCH_X86_64: u32 = 0xC000_003E;
/// The x32 flag of a syscall number on `x86_64` (`__X32_SYSCALL_BIT`): such a call is killed, not matched by name.
const X32_SYSCALL_BIT: u32 = 0x4000_0000;
/// The one name that returns ENOSYS instead of EPERM: its flags sit behind a pointer a filter cannot read, so glibc
/// falls back to clone when clone3 reports ENOSYS.
const ENOSYS_NAME: &str = "clone3";

/// `SECCOMP_RET_KILL_PROCESS`, `SECCOMP_RET_ALLOW`, `SECCOMP_RET_ERRNO` (linux/seccomp.h).
const RET_KILL_PROCESS: u32 = 0x8000_0000;
const RET_ALLOW: u32 = 0x7fff_0000;
const RET_ERRNO: u32 = 0x0005_0000;
/// errno values of the denial returns (asm-generic/errno-base.h, errno.h).
const EPERM: u32 = 1;
const ENOSYS: u32 = 38;
/// What the kernel answers for a family it does not have, so a program that tries one falls back as it does there.
const EAFNOSUPPORT: u32 = 97;

/// The kernel's limit on a classic BPF program (`BPF_MAXINSNS`).
pub const MAX_INSNS: usize = 4096;

/// Classic BPF opcodes (linux/filter.h): `BPF_LD|BPF_W|BPF_ABS`, `BPF_JMP|BPF_JEQ|BPF_K`, `BPF_JMP|BPF_JSET|BPF_K`,
/// `BPF_RET|BPF_K`.
const LD_W_ABS: u16 = 0x20;
const JEQ_K: u16 = 0x15;
const JSET_K: u16 = 0x45;
const RET_K: u16 = 0x06;
/// Offsets in struct `seccomp_data`: the syscall number, the architecture, and the low 32 bits of the first argument
/// (little endian, so the low half comes first).
const OFFSET_NR: u32 = 0;
const OFFSET_ARCH: u32 = 4;
const OFFSET_ARG0_LOW: u32 = 16;

/// The `x86_64` calls that make a socket. Both take the family as their first argument.
const SOCKET: u32 = 41;
const SOCKETPAIR: u32 = 53;

/// `x86_64` syscall numbers (the kernel's `unistd_64.h`): every name the config may deny, for the gates or for one path.
pub const X86_64_SYSCALLS: &[(&str, u32)] = &[
    ("mount", 165),
    ("umount2", 166),
    ("pivot_root", 155),
    ("chroot", 161),
    ("ptrace", 101),
    ("process_vm_readv", 310),
    ("process_vm_writev", 311),
    ("kexec_load", 246),
    ("kexec_file_load", 320),
    ("init_module", 175),
    ("finit_module", 313),
    ("delete_module", 176),
    ("bpf", 321),
    ("perf_event_open", 298),
    ("userfaultfd", 323),
    ("reboot", 169),
    ("swapon", 167),
    ("swapoff", 168),
    ("acct", 163),
    ("add_key", 248),
    ("request_key", 249),
    ("keyctl", 250),
    ("unshare", 272),
    ("setns", 308),
    ("open_by_handle_at", 304),
    ("name_to_handle_at", 303),
    ("pidfd_getfd", 438),
    ("fsopen", 430),
    ("fsconfig", 431),
    ("fsmount", 432),
    ("fspick", 433),
    ("move_mount", 429),
    ("open_tree", 428),
    ("mount_setattr", 442),
    ("personality", 135),
    ("clone3", 435),
    ("kcmp", 312),
    // io_uring makes sockets and opens files in the kernel, where no filter sees the operation.
    ("io_uring_setup", 425),
    ("io_uring_enter", 426),
    ("io_uring_register", 427),
];

/// Socket families (`AF_*` of the kernel's `linux/socket.h`, in lower case): every name the config may allow.
pub const SOCKET_FAMILIES: &[(&str, u32)] =
    &[("unix", 1), ("inet", 2), ("inet6", 10), ("netlink", 16), ("packet", 17), ("alg", 38), ("vsock", 40)];

/// One denied syscall: its `x86_64` number and the value its rule returns.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Rule {
    pub nr: u32,
    pub ret: u32,
}

/// The `x86_64` number of a syscall name, or None when the table has no such name.
#[must_use]
pub fn x86_64_number(name: &str) -> Option<u32> {
    X86_64_SYSCALLS.iter().find(|(known, _)| *known == name).map(|(_, nr)| *nr)
}

/// The rules for the configured names: each name through the table; clone3 returns ENOSYS, every other name EPERM. An
/// unknown name is an error (the gate fails closed, nothing is skipped). A name repeated keeps its first rule.
///
/// # Errors
///
/// Returns an error naming the name when it is not an `x86_64` syscall in the table.
pub fn rules(names: &[String]) -> Result<Vec<Rule>, String> {
    let mut out: Vec<Rule> = Vec::new();
    for name in names {
        let nr = x86_64_number(name)
            .ok_or_else(|| format!("gate_sandbox.seccomp_denied_syscalls: {name:?} is not an x86_64 syscall name"))?;
        if out.iter().any(|rule| rule.nr == nr) {
            continue;
        }
        let errno = if name == ENOSYS_NAME { ENOSYS } else { EPERM };
        out.push(Rule { nr, ret: RET_ERRNO | errno });
    }
    Ok(out)
}

/// The numbers of the configured socket families, each name through the table. An unknown name is an error (the gate fails
/// closed, nothing is skipped).
///
/// # Errors
///
/// Returns an error naming the name when it is not in the table.
pub fn family_numbers(names: &[String]) -> Result<Vec<u32>, String> {
    let number = |name: &String| {
        SOCKET_FAMILIES.iter().find(|(known, _)| known == name).map(|(_, number)| *number).ok_or_else(|| {
            format!("gate_sandbox.seccomp_allowed_socket_families: {name:?} is not a known socket family")
        })
    };
    names.iter().map(number).collect()
}

/// The denied names of a `gate_sandbox` section (its `seccomp_denied_syscalls` list of strings).
///
/// # Errors
///
/// Returns an error when the section has no `seccomp_denied_syscalls` list, or any item of it is not a string.
pub fn denied_names(section: &Map<String, Value>) -> Result<Vec<String>, String> {
    name_list(section, "seccomp_denied_syscalls")
}

/// The denied names of a sandbox other than the gates' that shares their list (`path`, e.g. `opencode`): the shared names
/// without the ones `seccomp_<path>_not_denied_syscalls` lists, plus those of `seccomp_<path>_also_denied_syscalls`. So a
/// name added to the shared list reaches every path that doesn't name it as its difference.
///
/// # Errors
///
/// Returns an error when one of the three lists is missing or malformed, when a name that is not denied is not in the shared
/// list (it would do nothing), or when a name that is denied besides is not an `x86_64` syscall in the table.
pub fn denied_names_for(section: &Map<String, Value>, path: &str) -> Result<Vec<String>, String> {
    let (not_key, also_key) = (format!("seccomp_{path}_not_denied_syscalls"), format!("seccomp_{path}_also_denied_syscalls"));
    let (shared, not_denied, also) = (denied_names(section)?, name_list(section, &not_key)?, name_list(section, &also_key)?);
    if let Some(name) = not_denied.iter().find(|name| !shared.contains(name)) {
        return Err(format!("gate_sandbox.{not_key}: {name:?} is not in gate_sandbox.seccomp_denied_syscalls"));
    }
    if let Some(name) = also.iter().find(|name| x86_64_number(name).is_none()) {
        return Err(format!("gate_sandbox.{also_key}: {name:?} is not an x86_64 syscall name"));
    }
    Ok(shared.into_iter().filter(|name| !not_denied.contains(name)).chain(also).collect())
}

/// The socket families a `gate_sandbox` section allows (its `seccomp_allowed_socket_families` list of strings).
///
/// # Errors
///
/// Returns an error when the section has no `seccomp_allowed_socket_families` list, or any item of it is not a string.
pub fn allowed_family_names(section: &Map<String, Value>) -> Result<Vec<String>, String> {
    name_list(section, "seccomp_allowed_socket_families")
}

fn name_list(section: &Map<String, Value>, key: &str) -> Result<Vec<String>, String> {
    section
        .get(key)
        .and_then(Value::as_array)
        .and_then(|items| items.iter().map(|v| v.as_str().map(str::to_string)).collect())
        .ok_or_else(|| format!("gate_sandbox.{key} must be a list of strings"))
}

/// The filter for `x86_64` with the configured syscalls denied and only the configured socket families allowed.
///
/// # Errors
///
/// Returns the errors of [`rules`], [`family_numbers`] and [`program`].
pub fn filter(denied: &[String], families: &[String]) -> Result<Vec<u8>, String> {
    program(AUDIT_ARCH_X86_64, &rules(denied)?, &family_numbers(families)?)
}

#[derive(Clone, Copy, Debug)]
struct Insn {
    code: u16,
    jt: u8,
    jf: u8,
    k: u32,
}

fn load(offset: u32) -> Insn {
    Insn { code: LD_W_ABS, jt: 0, jf: 0, k: offset }
}

fn ret(value: u32) -> Insn {
    Insn { code: RET_K, jt: 0, jf: 0, k: value }
}

/// The end of the program, reached with the syscall number loaded: every call but `socket` and `socketpair` is allowed,
/// and those two only for `families`. The family is a C int: the kernel drops the upper 32 bits of the argument, so only
/// the low 32 are compared. No other call can make a socket of a new family while the `io_uring` calls are denied:
/// `accept` keeps the family of its listener, and `socketcall` belongs to an architecture that is killed.
fn family_check(families: &[u32]) -> Vec<Insn> {
    let mut insns = vec![
        Insn { code: JEQ_K, jt: 2, jf: 0, k: SOCKET },
        Insn { code: JEQ_K, jt: 1, jf: 0, k: SOCKETPAIR },
        ret(RET_ALLOW),
        load(OFFSET_ARG0_LOW),
    ];
    for family in families {
        insns.push(Insn { code: JEQ_K, jt: 0, jf: 1, k: *family });
        insns.push(ret(RET_ALLOW));
    }
    insns.push(ret(RET_ERRNO | EAFNOSUPPORT));
    insns
}

/// The classic BPF program for `arch`: a foreign architecture is killed; an x32 call is killed; each rule's number
/// returns its value; a socket needs one of `families`; every other syscall is allowed. Layout (jumps are relative to the
/// next instruction):
///   0 load arch; 1 if arch == `AUDIT_ARCH_X86_64` skip the kill; 2 kill; 3 load nr; 4 if nr has the x32 bit fall to 5,
///   else skip 5; 5 kill; then per rule: JEQ nr (match falls to its RET, else skips it), RET value; last [`family_check`].
/// Returns the 8-byte `sock_filter` records, little endian.
///
/// # Errors
///
/// Returns an error when the program would need more than `MAX_INSNS` instructions, the kernel's limit.
pub fn program(arch: u32, rules: &[Rule], families: &[u32]) -> Result<Vec<u8>, String> {
    let mut insns = vec![
        load(OFFSET_ARCH),
        Insn { code: JEQ_K, jt: 1, jf: 0, k: arch },
        ret(RET_KILL_PROCESS),
        load(OFFSET_NR),
        Insn { code: JSET_K, jt: 0, jf: 1, k: X32_SYSCALL_BIT },
        ret(RET_KILL_PROCESS),
    ];
    for rule in rules {
        insns.push(Insn { code: JEQ_K, jt: 0, jf: 1, k: rule.nr });
        insns.push(ret(rule.ret));
    }
    insns.extend(family_check(families));
    if insns.len() > MAX_INSNS {
        return Err(format!("seccomp program needs {} instructions, the kernel allows {MAX_INSNS}", insns.len()));
    }
    let mut bytes = Vec::with_capacity(insns.len() * 8);
    for insn in &insns {
        bytes.extend_from_slice(&insn.code.to_le_bytes());
        bytes.push(insn.jt);
        bytes.push(insn.jf);
        bytes.extend_from_slice(&insn.k.to_le_bytes());
    }
    Ok(bytes)
}

static FILE_COUNT: AtomicU64 = AtomicU64::new(0);

/// The program in an unlinked file (`unlinked_file`): the descriptor is what bwrap's --seccomp reads.
///
/// # Errors
///
/// Returns the errors of [`unlinked_file`].
pub fn write_program_file(dir: &Path, program: &[u8]) -> io::Result<File> {
    unlinked_file(dir, "seccomp", program)
}

/// `bytes` in an unlinked file under `dir`, rewound to its start. The name is removed before any bytes
/// are written. The caller closes the descriptor.
///
/// # Errors
///
/// Returns an `io::Error` when the file can't be created, written, rewound or unlinked.
pub(crate) fn unlinked_file(dir: &Path, stem: &str, bytes: &[u8]) -> io::Result<File> {
    let n = FILE_COUNT.fetch_add(1, Ordering::Relaxed);
    let path = dir.join(format!("{stem}-{}-{n}", std::process::id()));
    let mut file = OpenOptions::new().read(true).write(true).create_new(true).mode(0o600).open(&path)?;
    fs::remove_file(&path)?;
    file.write_all(bytes)?;
    file.rewind()?;
    Ok(file)
}

/// bwrap's argv with `--seccomp FD` after bwrap's path (bwrap's options come before `--`, so the position is free).
#[must_use]
pub fn with_seccomp_argv(mut argv: Vec<String>, fd: i32) -> Vec<String> {
    let at = argv.len().min(1);
    argv.splice(at..at, ["--seccomp".to_string(), fd.to_string()]);
    argv
}
